"""Keep task drill-downs from completed Optimizer requests in PostgreSQL."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from functools import cached_property

from . import db
from .details import ReportSource, apply_report_update, employee_metric, task_detail_updates

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaskReport:
    client_id: int
    kind: str
    day: date
    today: date
    extras: dict
    source_at: datetime | None

    @cached_property
    def fingerprint(self) -> str:
        section = self.extras.get(self.kind) or {}
        items = section.get("items")
        if items is not None:
            items = sorted(items, key=lambda item: str(item["id"]))
        followups = None
        if self.kind == "tasks_prev" and (current := (self.extras.get("tasks") or {}).get("items")) is not None:
            followups = sorted({key for item in current if item["category"] == "development"
                                and (key := employee_metric(item))})
        # Ignore manual total overrides, which are applied when returning the saved rows.
        parts = [section.get("week_start"), items, followups, items is None and self.day < self.today]
        data = json.dumps(parts, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(data).hexdigest()

    @property
    def displayed_total(self) -> int | None:
        if self.kind == "daily_tasks_detail":
            return self.extras.get("tasks_created")
        return (self.extras.get(self.kind) or {}).get("total")


class ReportJob:
    """A single upstream load, replayable by multiple streams even if the first disconnects."""

    def __init__(self):
        self.updates: list[dict] = []
        self.changed = asyncio.Event()
        self.task: asyncio.Task

    def append(self, update: dict) -> None:
        self.updates.append(update)
        self.changed.set()
        self.changed = asyncio.Event()

    async def stream(self):
        index = 0
        while True:
            changed = self.changed
            while index < len(self.updates):
                yield self.updates[index]
                index += 1
            if self.task.done():
                self.task.result()
                return
            await changed.wait()


class DetailReports:
    def __init__(self):
        self.jobs = {}
        self.queued = {}
        self.worker: asyncio.Task | None = None

    def job(self, request: TaskReport, source: ReportSource | None = None) -> ReportJob:
        key = (request.client_id, request.day, request.kind, request.fingerprint, request.source_at)
        if key in self.jobs:
            return self.jobs[key]
        job = ReportJob()
        self.jobs[key] = job
        started_at = request.source_at or db.now()
        job.task = asyncio.create_task(self._collect(request, source or ReportSource(request.client_id), job, started_at))

        def finished(task: asyncio.Task) -> None:
            self.jobs.pop(key, None)
            job.changed.set()
            if not task.cancelled() and (error := task.exception()) is not None:
                log.warning("task details failed for client %s (%s): %s", request.client_id, request.kind, error)

        job.task.add_done_callback(finished)
        return job

    async def _collect(self, request: TaskReport, source: ReportSource, job: ReportJob, started_at: datetime) -> None:
        report = {}
        async for update in task_detail_updates(request.client_id, request.kind, request.day, request.today,
                                                request.extras, source=source):
            report = apply_report_update(report, update)
            job.append(update)
        if report.get("items") is not None:
            data = {**report, "day": request.day.isoformat()}
            if isinstance(data.get("week_start"), date):
                data["week_start"] = data["week_start"].isoformat()
            try:
                await asyncio.to_thread(db.save_detail_report, request.client_id, request.day, request.kind,
                                        request.fingerprint, started_at, data, not source.failed)
            except Exception:
                log.exception("could not save task details for client %s", request.client_id)

    async def updates(self, request: TaskReport, saved: dict | None):
        if saved and saved["fingerprint"] == request.fingerprint:
            needs_refresh = not saved["complete"] or (request.source_at is not None and saved["source_at"] < request.source_at)
            yield {"report": {**saved["data"], "displayed_total": request.displayed_total},
                   "refresh_pending": needs_refresh}
            return
        if request.kind == "daily_tasks_detail" and (request.extras.get(request.kind) or {}).get("items") is not None:
            async for update in task_detail_updates(request.client_id, request.kind, request.day, request.today,
                                                    request.extras):
                yield update
            return
        async for update in self.job(request).stream():
            if "report" in update:
                yield {"report": {**update["report"], "displayed_total": request.displayed_total}}
            else:
                yield update

    def schedule(self, client_id: int, day: date, fetched_at: datetime, extras: dict, client, wait) -> None:
        # Daily task lists and signal breakdowns are saved by the primary collector.
        if not any((extras.get(kind) or {}).get("items") is not None for kind in ("tasks", "tasks_prev")):
            return
        self.queued[client_id] = (day, fetched_at, extras, client)
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._warm(wait))

    async def _warm(self, wait) -> None:
        while self.queued:
            await wait()
            client_id = next(iter(self.queued))
            day, fetched_at, extras, client = self.queued.pop(client_id)
            try:
                records = await asyncio.to_thread(db.query, """
                    SELECT kind, fingerprint, source_at, complete FROM app.detail_reports
                    WHERE client_id = %s AND day = %s
                """, (client_id, day))
                saved_by_kind = {row["kind"]: row for row in records}
                for kind in ("tasks", "tasks_prev"):
                    if (extras.get(kind) or {}).get("items") is None:
                        continue
                    request = TaskReport(client_id, kind, day, day, extras, fetched_at)
                    saved = saved_by_kind.get(kind)
                    if (saved and saved["complete"] and saved["fingerprint"] == request.fingerprint
                            and saved["source_at"] >= fetched_at):
                        continue
                    await asyncio.shield(self.job(request, ReportSource(client_id, client, wait)).task)
            except Exception:
                log.exception("background task details refresh failed for client %s", client_id)

    async def close(self) -> None:
        tasks = [job.task for job in self.jobs.values()]
        if self.worker is not None:
            tasks.append(self.worker)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.queued.clear()
        self.jobs.clear()
        self.worker = None


detail_reports = DetailReports()
