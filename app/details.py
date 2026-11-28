"""Drill-downs for the task and branch signal figures."""

import asyncio
import logging
from copy import deepcopy
from datetime import date, datetime, timedelta

from . import db
from .local_time import SAMARA
from .optimizer import OptimizerClient, OptimizerError, ServerBusyError
from .tasks import weekly_breakdown

log = logging.getLogger(__name__)
RESULTS = ("audio", "manual", "empty", "unknown")
TASK_DETAILS = {"tasks_prev", "tasks", "daily_tasks_detail"}


class ReportSource:
    def __init__(self, client_id: int, client: OptimizerClient | None = None, wait=None):
        self.client_id = client_id
        self.client = client
        self.wait = wait
        self.unavailable = False
        self.failed = False

    async def fetch(self, method, *args):
        if self.unavailable:
            return None
        try:
            if self.wait is not None:
                await self.wait()
            if self.client is None:
                from .collector import collector

                try:
                    self.client = await collector.report_client(self.client_id)
                except OptimizerError:
                    self.unavailable = True
                    raise
            return await method(self.client, *args)
        except (OptimizerError, KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
            self.failed = True
            if isinstance(exc, ServerBusyError):
                self.unavailable = True
            log.info("client %s report source unavailable: %s", self.client_id, exc)
        return None


def employee_metric(task: dict) -> tuple[str, str] | None:
    employee, metric = task.get("employee_id"), task.get("metric")
    return (employee, metric.strip().casefold()) if employee and metric else None


async def task_details(client_id: int, kind: str, report_day: date, today: date, extras: dict) -> dict:
    return await collect_report(task_detail_updates(client_id, kind, report_day, today, extras))


async def collect_report(updates) -> dict:
    report = {}
    async for update in updates:
        report = apply_report_update(report, update)
    return report


def apply_report_update(report: dict, update: dict) -> dict:
    if "report" in update:
        return deepcopy(update["report"])
    report["items"][update["index"]].update(update["task"])
    report["results"] = update["results"]
    return report


def result_method(recording: bool | None, has_result: bool | None) -> str:
    if recording is None:
        return "unknown"
    if recording:
        return "audio"
    return "manual" if has_result else "empty"


async def task_detail_updates(client_id: int, kind: str, report_day: date, today: date, extras: dict, *,
                              source: ReportSource | None = None):
    source = source or ReportSource(client_id)
    daily = kind == "daily_tasks_detail"
    previous = kind == "tasks_prev"
    section = extras.get(kind) or {}
    items = section.get("items")
    monday = report_day - timedelta(days=report_day.weekday())
    week = monday - timedelta(days=7) if previous else monday
    if not daily and section.get("week_start"):
        week = date.fromisoformat(section["week_start"])
    displayed = extras.get("tasks_created") if daily else section.get("total")
    as_of = report_day if report_day < today else None
    reconstructed = items is None

    async def fetch_week(start: date):
        return await source.fetch(OptimizerClient.tasks_week, start)

    async def fetch_breakdown(start: date):
        data = await fetch_week(start)
        if data is None:
            return {}
        try:
            return weekly_breakdown(data, as_of)
        except (KeyError, TypeError, ValueError):
            source.failed = True
            log.warning("client %s returned an invalid task list for %s", client_id, start)
            return {}

    if reconstructed:
        if daily:
            weeks = [await fetch_week(monday + timedelta(days=offset)) for offset in (-7, 0, 7)]
            if all(isinstance(w, dict) for w in weeks):
                at = datetime.combine(report_day, datetime.min.time(), tzinfo=SAMARA)
                data = await source.fetch(OptimizerClient.daily_tasks, at, weeks)
                section = (data or {}).get(kind) or {}
        else:
            section = await fetch_breakdown(week)
        items = section.get("items")
    result = {"day": report_day, "week_start": None if daily else week, "counts": section.get("counts"),
              "displayed_total": displayed, "reconstructed": reconstructed and as_of is not None}
    if items is None:
        yield {"report": {**result, "items": None}}
        return

    rows = [{key: task[key] for key in ("category", "person", "metric", "assigned_day", "status")} for task in items]
    if daily:
        yield {"report": {**result, "items": rows, "results": None}}
        return

    methods = dict.fromkeys(RESULTS, 0)
    pending = []
    for index, (task, row) in enumerate(zip(items, rows)):
        check_recording = task["status"] == "completed" and task["recording"] is None
        if task["status"] == "completed" and not check_recording:
            row["result"] = result_method(task["recording"], task["has_result"])
            methods[row["result"]] += 1
        key = (task["employee_id"], task["metric"], task["assigned_day"])
        check_dynamics = task["category"] != "organizational" and all(key)
        if task["category"] != "organizational" and task["metric"] and not check_dynamics:
            row["dynamics"] = None
        if check_recording or check_dynamics:
            pending.append((index, task, check_recording, key if check_dynamics else None))
    yield {"report": {**result, "items": rows, "results": dict(methods)}}

    dynamics = {}
    followups = None
    followups_checked = False
    for index, task, check_recording, key in pending:
        patch = {}
        if check_recording:
            recording = await source.fetch(OptimizerClient.recording_present, task["id"], as_of)
            patch["result"] = result_method(recording, task["has_result"])
            methods[patch["result"]] += 1
        if key is not None:
            if key not in dynamics:
                dynamics[key] = await source.fetch(OptimizerClient.task_dynamics, *key)
            patch["dynamics"] = dynamics[key]
        if previous and (patch.get("dynamics") or {}).get("trend") == "declined":
            if not followups_checked:
                followups_checked = True
                current = (extras.get("tasks") or {}).get("items")
                if current is None:
                    current = (await fetch_breakdown(week + timedelta(days=7))).get("items")
                if current is not None:
                    followups = {metric for item in current if item["category"] == "development"
                                 and (metric := employee_metric(item))}
            patch["followup"] = None if followups is None else employee_metric(task) in followups
        yield {"index": index, "task": patch, "results": dict(methods)}


async def signal_details(client_id: int, day: date, branches: list[dict] | None, signal: dict | None, *,
                         source: ReportSource | None = None) -> dict:
    source = source or ReportSource(client_id)
    if branches is None:
        started_at = db.now()
        branches = await source.fetch(OptimizerClient.branches)
        if branches is not None and not source.failed:
            try:
                await asyncio.to_thread(db.save_detail_report, client_id, day, "signals", "roster-v1",
                                        started_at, {"branches": branches})
            except Exception:
                log.exception("could not save branch roster for client %s", client_id)
    counts = signal["counts"]["branches"] if signal else {}
    roster = {str(branch["id"]): branch["name"] for branch in branches or []}
    for branch_id, row in counts.items():
        roster.setdefault(branch_id, row.get("name") or branch_id)
    return {"day": day, "roster_available": branches is not None, "branches": [
        {"name": name, "done": counts[branch_id]["done"], "total": counts[branch_id]["total"]}
        if branch_id in counts else {"name": name, "done": None, "total": None}
        for branch_id, name in sorted(roster.items(), key=lambda pair: pair[1].casefold())
    ]}
