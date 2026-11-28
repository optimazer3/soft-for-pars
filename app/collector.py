"""Collecting data from all clients, with progress tracking and load protection.

Protection layers (all tuneable in Settings):
1. Throttle: one request at a time per site, a pause between requests, a cap on parallel
   requests and request rate for the whole optmzr.ru domain (throttle.py).
2. Retries only on temporary errors, with growing pauses; Retry-After / 429 pause the domain.
3. Circuit breaker: if several clients in a row hit server errors, the run pauses, and if the
   server is still struggling the rest of that domain is skipped until the next run.
4. Cooldown: a client that was collected successfully a few minutes ago is not re-collected.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from datetime import date
from urllib.parse import urlsplit

import httpx

from . import db
from .detail_cache import detail_reports
from .history import collect_history, historical_activity
from .local_time import timestamp
from .metrics import needs_report
from .optimizer import OptimizerClient, OptimizerError, ServerBusyError, has_mixed_activity
from .throttle import Throttle, ThrottleConfig, domain_of

log = logging.getLogger("collector")


def adb(fn, *args):
    """Run a (blocking, network) database call without stalling the event loop."""
    return asyncio.to_thread(fn, *args)

DOMAIN_FAILS_TO_PAUSE = 2      # consecutive "server busy" clients before a pause
DOMAIN_PAUSE_SECONDS = 60
DOMAIN_FAILS_TO_STOP = 4       # ... and before giving up on the domain for this run


class CooldownError(OptimizerError):
    pass


@dataclass
class SyncState:
    running: bool = False
    total: int = 0
    done: int = 0
    failed: int = 0
    skipped: int = 0
    requests: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    trigger: str | None = None  # "manual" | "schedule"
    note: str | None = None     # e.g. "Пауза 60 с: сервер отвечает ошибками"
    active: list[int] = field(default_factory=list)


class Collector:
    def __init__(self) -> None:
        self.state = SyncState()
        self.throttle = Throttle()
        self._http: httpx.AsyncClient | None = None
        self._client_locks: dict[int, asyncio.Lock] = {}
        self._run_lock = asyncio.Lock()
        self._run_task: asyncio.Task | None = None

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                headers={"User-Agent": "OptimizerDashboard/1.0 (internal KPI collector)",
                         "Accept": "application/json"},
                follow_redirects=True,
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            )
        return self._http

    async def close(self) -> None:
        if self._run_task is not None and not self._run_task.done():
            self._run_task.cancel()
            await asyncio.gather(self._run_task, return_exceptions=True)
        await detail_reports.close()
        if self._http:
            await self._http.aclose()

    async def _wait_for_collection(self) -> None:
        while self.state.running or self.state.active:
            await asyncio.sleep(0.25)

    def status(self) -> dict:
        return asdict(self.state)

    async def _apply_settings(self) -> dict:
        s = await adb(db.get_settings)
        self.throttle.configure(ThrottleConfig(
            host_interval=max(0.2, int(s.get("request_interval_ms") or 700) / 1000),
            domain_interval=0.3,
            domain_parallel=max(1, min(5, int(s.get("concurrency") or 2))),
        ))
        return s

    def _client(self, base_url: str, login: str, password: str) -> OptimizerClient:
        return OptimizerClient(base_url, login, password, self.http, self.throttle)

    async def report_client(self, client_id: int) -> OptimizerClient:
        row = await adb(db.query_one, "SELECT * FROM app.clients WHERE id = %s", (client_id,))
        if not row or not row.get("password"):
            raise OptimizerError("Укажите пароль клиента")
        await self._apply_settings()
        client = self._client(row["base_url"], row["login"], row["password"])
        await client.login()
        return client

    async def test_connection(self, base_url: str, login: str, password: str) -> dict:
        await self._apply_settings()
        client = self._client(base_url, login, password)
        user = await client.login()
        branches = await client.branches()
        period = await client.default_period()
        return {
            "base_url": client.base_url,
            "user": user.get("full_name") or user.get("email"),
            "role": user.get("role"),
            "period": period,
            "branches": [b["name"] for b in branches],
        }

    async def sync_daily_signals(self, client_id: int, day: date) -> bool:
        lock = self._client_locks.setdefault(client_id, asyncio.Lock())
        async with lock:
            existing = await adb(db.latest_signals, client_id, day, True)
            if db.signals_complete(existing):
                return True
            row = await adb(db.query_one, "SELECT * FROM app.clients WHERE id = %s", (client_id,))
            if not row or not row.get("password"):
                raise OptimizerError("Укажите пароль клиента")
            await self._apply_settings()
            client = self._client(row["base_url"], row["login"], row["password"])
            signals = await client.collect_daily_signals(day)
            if signals:
                await adb(db.save_daily_signals, client_id, day, signals)
            return signals is not None or existing is not None

    async def sync_report(self, client_id: int, day: date) -> None:
        now = db.now()
        if day == now.date():
            result = await self.sync_client(client_id, respect_cooldown=False, missing_day=day)
            if not result["ok"]:
                raise OptimizerError(result["error"])
            if result.get("skipped"):
                await self.sync_daily_signals(client_id, day)
            return
        lock = self._client_locks.setdefault(client_id, asyncio.Lock())
        async with lock:
            snapshot = await adb(db.latest_snapshot, client_id, day)
            signals = await adb(db.latest_signals, client_id, day, True)
            archive = await adb(db.historical_report, client_id, day)
            if not needs_report(snapshot, signals, archive):
                return
            row = await adb(db.query_one, "SELECT * FROM app.clients WHERE id = %s", (client_id,))
            if not row or not row.get("password"):
                raise OptimizerError("Укажите пароль клиента")
            await self._apply_settings()
            client = self._client(row["base_url"], row["login"], row["password"])
            at = now.replace(year=day.year, month=day.month, day=day.day)
            if archive is not None and (snapshot or archive.get("full")):
                await client.login()
                activity = await client._optional(historical_activity(client, day, now.date()))
                data = {**archive, "activity_scope": "team",
                        "extras": {**(archive.get("extras") or {}), "activity": activity}}
                counts = None
            else:
                data, counts = await collect_history(client, at, now.date(), snapshot=snapshot,
                                                     has_signals=db.signals_complete(signals))
            await adb(db.save_historical_report, client_id, day, data, counts)

    @staticmethod
    def _fresh(row: dict, cooldown_min: int) -> float | None:
        """Minutes since the last successful collection if it is within the cooldown."""
        if not cooldown_min or row["last_status"] != "ok" or not row["last_sync_at"]:
            return None
        ago = (db.now() - timestamp(row["last_sync_at"])).total_seconds() / 60
        return ago if ago < cooldown_min else None

    async def sync_client(self, client_id: int, respect_cooldown: bool = True, *,
                          missing_day: date | None = None, settings: dict | None = None) -> dict:
        if settings is None:
            settings = await self._apply_settings()
        lock = self._client_locks.setdefault(client_id, asyncio.Lock())
        async with lock:
            at = db.now()
            if missing_day is not None:
                if missing_day != at.date():
                    return {"ok": False, "error": "Обновите страницу и выберите дату снова"}
                snapshot = await adb(db.latest_snapshot, client_id, missing_day)
                if snapshot and not has_mixed_activity(snapshot.get("extras")):
                    return {"ok": True, "skipped": True}
            row = await adb(db.query_one, "SELECT * FROM app.clients WHERE id = %s", (client_id,))
            if not row:
                raise OptimizerError("Клиент не найден")
            cooldown = int(settings.get("cooldown_min") or 0)
            ago = self._fresh(row, cooldown) if respect_cooldown else None
            if ago is not None:
                wait = max(1, round(cooldown - ago))
                raise CooldownError(f"Данные обновлялись {round(ago)} мин назад. Повторно — через {wait} мин "
                                    f"(защита от лишней нагрузки на сайт)")
            self.state.active.append(client_id)
            try:
                await adb(db.execute, "UPDATE app.clients SET last_status = 'running' WHERE id = %s", (client_id,))
                if not row.get("password"):
                    raise OptimizerError("Не задан пароль клиента — укажите его в редактировании клиента")
                client = self._client(row["base_url"], row["login"], row["password"])
                res = await client.collect(at=at)
                fetched_at = await adb(db.save_snapshot, client_id, res.period, res.source_updated_at,
                                       res.kpi, res.branches, res.progress, res.extras, at, res.signals)
                await adb(db.execute,
                          "UPDATE app.clients SET last_status = 'ok', last_error = NULL, last_sync_at = %s WHERE id = %s",
                          (db.now(), client_id))
                detail_reports.schedule(client_id, at.date(), fetched_at, res.extras, client, self._wait_for_collection)
                return {"ok": True}
            except Exception as exc:  # noqa: BLE001 - every failure is reported to the UI
                msg = str(exc) if isinstance(exc, OptimizerError) else f"{type(exc).__name__}: {exc}"
                log.warning("sync %s failed: %s", client_id, msg)
                await adb(db.execute,
                          "UPDATE app.clients SET last_status = 'error', last_error = %s, last_sync_at = %s WHERE id = %s",
                          (msg, db.now(), client_id))
                return {"ok": False, "error": msg, "busy": isinstance(exc, ServerBusyError)}
            finally:
                if client_id in self.state.active:
                    self.state.active.remove(client_id)

    async def start_sync_all(self, trigger: str = "manual") -> dict:
        """Return the new run's initialized progress, or the active run's progress."""
        async with self._run_lock:
            if self._run_task is None or self._run_task.done():
                await self._start_run(trigger)
            return self.status()

    async def _start_run(self, trigger: str) -> None:
        settings = await self._apply_settings()
        rows = await adb(db.query, "SELECT * FROM app.clients WHERE enabled ORDER BY name")
        self.state = SyncState(running=bool(rows), total=len(rows), started_at=db.now_iso(), trigger=trigger)
        self._run_task = None
        if rows:
            self._run_task = asyncio.create_task(self._sync_all(settings, rows))
            self._run_task.add_done_callback(self._run_finished)
        else:
            self.state.finished_at = db.now_iso()

    async def run_scheduled(self) -> dict | None:
        async with self._run_lock:
            if self._run_task is not None and not self._run_task.done():
                return None
            await self._start_run("schedule")
            state, task = self.state, self._run_task
        log.info("scheduled collection started: clients=%s, started_at=%s", state.total, state.started_at)
        if task is not None:
            await asyncio.shield(task)
        return asdict(state)

    async def sync_all(self, trigger: str = "manual") -> None:
        await self.start_sync_all(trigger)
        task = self._run_task
        if task is not None:
            await asyncio.shield(task)

    def _run_finished(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            log.error("collection failed", exc_info=(type(error), error, error.__traceback__))
            if task is self._run_task:
                self.state.failed += self.state.total - self.state.done
                self.state.done = self.state.total
                self.state.running = False
                self.state.finished_at = db.now_iso()
                self.state.note = "Не удалось завершить обновление. Попробуйте ещё раз."

    async def _sync_all(self, settings: dict, rows: list[dict]) -> None:
        cooldown = int(settings.get("cooldown_min") or 0) if self.state.trigger != "schedule" else 0
        requests_before = self.throttle.requests_sent

        todo = []
        for r in rows:
            if self._fresh(r, cooldown) is not None:
                self.state.done += 1
                self.state.skipped += 1
            else:
                todo.append(r)

        # Clients of one domain share a queue; a struggling domain can be paused/stopped
        # without affecting the others.
        by_domain: dict[str, list[dict]] = {}
        for r in todo:
            by_domain.setdefault(domain_of(urlsplit(r["base_url"]).netloc), []).append(r)

        parallel = max(1, min(5, len(todo)))

        async def run_domain(domain: str, queue: list[dict]) -> None:
            fails = 0
            stopped = False
            lock = asyncio.Lock()

            async def worker() -> None:
                nonlocal fails, stopped
                while True:
                    async with lock:
                        if not queue:
                            return
                        row = queue.pop(0)
                    if stopped:
                        # last_sync_at is left alone: no attempt was made
                        try:
                            await adb(db.execute,
                                      "UPDATE app.clients SET last_status = 'error', last_error = %s WHERE id = %s",
                                      ("Сайт Оптимайзера перегружен — обновление отложено до следующего запуска",
                                       row["id"]))
                        except Exception:
                            log.exception("failed to record skipped client %s", row["id"])
                        self.state.done += 1
                        self.state.failed += 1
                        continue
                    try:
                        result = await self.sync_client(row["id"], respect_cooldown=False, settings=settings)
                    except Exception as exc:  # noqa: BLE001 - e.g. the client was deleted meanwhile
                        log.warning("sync %s skipped: %s", row["id"], exc)
                        result = {"ok": False, "busy": False}
                    self.state.done += 1
                    self.state.requests = self.throttle.requests_sent - requests_before
                    if result["ok"]:
                        fails = 0
                        continue
                    self.state.failed += 1
                    if not result.get("busy"):
                        continue
                    fails += 1
                    if fails >= DOMAIN_FAILS_TO_STOP:
                        stopped = True
                        self.state.note = f"{domain}: сервер не справляется — остальные клиенты пропущены"
                        log.warning(self.state.note)
                    elif fails >= DOMAIN_FAILS_TO_PAUSE:
                        self.state.note = f"{domain}: сервер отвечает ошибками — пауза {DOMAIN_PAUSE_SECONDS} с"
                        log.warning(self.state.note)
                        self.throttle.cool_down(domain, DOMAIN_PAUSE_SECONDS)

            await asyncio.gather(*(worker() for _ in range(parallel)))

        try:
            await asyncio.gather(*(run_domain(d, q) for d, q in by_domain.items()))
        finally:
            self.state.requests = self.throttle.requests_sent - requests_before
            self.state.running = False
            self.state.finished_at = db.now_iso()
            try:
                removed = await adb(db.prune_snapshots, int(settings.get("snapshot_retention_days") or 7))
                if removed:
                    log.info("pruned %s old snapshots", removed)
            except Exception:  # noqa: BLE001
                log.exception("snapshot pruning failed")


collector = Collector()

