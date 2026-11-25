"""Client for an Optimizer site (https://<client>.optmzr.ru).

The site's frontend talks to a JSON API under /summary_api:
  POST /summary_api/api/auth/login   {"email": <login>, "password": ...} -> {"access_token": ...}
  GET  /summary_api/api/default-period                 -> {"period": "YYYY-MM"}
  GET  /summary_api/api/branches                       -> [{"id", "name", "is_active", ...}]
  GET  /summary_api/api/kpi?period=..&branch_guids=..  -> {metric: {current, plan, execution, status}}
  GET  /summary_api/api/monthly-progress?period=..&branch_guids=..
       -> {execution_percent, progress_percent, forecast_percent, plan_amount, fact_amount}
          ("План продаж на очки выполнен на …%" on the home page)

Every request goes through a shared Throttle (see throttle.py) and is retried
with exponential backoff only on temporary server problems.
"""
from __future__ import annotations

import asyncio
import random
from datetime import date, datetime, timedelta
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

import httpx

from .throttle import Throttle

API_PREFIX = "/summary_api"
TIMEOUT = httpx.Timeout(30.0, connect=15.0)
ATTEMPTS = 3
BACKOFF = (3.0, 10.0)        # pause before the 2nd and 3rd attempt (plus jitter)
MAX_RETRY_AFTER = 120.0
RETRY_STATUSES = {429, 502, 503, 504}
TEAM_ROLES = {"EMPLOYEE", "SALES_HEAD", "COMMERCIAL_DIRECTOR"}


def team_activity_minutes(rows: list[dict], length: int) -> list[float]:
    totals = [0.0] * length
    for row in rows:
        if row.get("role") not in TEAM_ROLES:
            continue
        for i, bucket in enumerate((row.get("weeks") or [])[:length]):
            totals[i] += float(bucket.get("minutes") or 0)
    return totals


def has_mixed_activity(extras: dict | None) -> bool:
    activity = (extras or {}).get("activity")
    return bool(activity and activity.get("scope") != "team")


class OptimizerError(Exception):
    """Error with a human readable (Russian) message for the UI."""


class ServerBusyError(OptimizerError):
    """The site is down / overloaded / rate limiting us: back off, don't push harder."""


def normalize_base_url(raw: str) -> str:
    """'demo-optics.optmzr.ru/login' -> 'https://demo-optics.optmzr.ru'."""
    raw = (raw or "").strip()
    if not raw:
        raise OptimizerError("Укажите адрес сайта")
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    if not parts.netloc:
        raise OptimizerError("Некорректный адрес сайта")
    return f"{parts.scheme}://{parts.netloc}".lower()


@dataclass
class CollectResult:
    period: str
    kpi: dict
    progress: dict | None = None
    branches: list[dict] = field(default_factory=list)
    source_updated_at: str | None = None
    extras: dict = field(default_factory=dict)  # activity, tasks, badges (whole company)
    signals: dict = field(default_factory=dict)


class OptimizerClient:
    def __init__(self, base_url: str, login: str, password: str,
                 http: httpx.AsyncClient, throttle: Throttle):
        self.base_url = normalize_base_url(base_url)
        self.host = urlsplit(self.base_url).netloc
        self.api = self.base_url + API_PREFIX
        self.login_name = login
        self.password = password
        self.http = http
        self.throttle = throttle
        self.token: str | None = None
        self.user: dict | None = None

    async def _request(self, method: str, path: str, **kw) -> httpx.Response:
        headers = kw.pop("headers", {})
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        problem = ""
        for attempt in range(ATTEMPTS):
            if attempt:
                delay = BACKOFF[min(attempt - 1, len(BACKOFF) - 1)]
                await asyncio.sleep(delay * random.uniform(1.0, 1.5))
            try:
                async with self.throttle.slot(self.host):
                    resp = await self.http.request(method, self.api + path, headers=headers,
                                                   timeout=TIMEOUT, **kw)
            except httpx.TimeoutException:
                problem = "сайт не ответил вовремя"
                continue
            except httpx.HTTPError as exc:
                problem = f"нет соединения ({type(exc).__name__})"
                continue
            if resp.status_code not in RETRY_STATUSES:
                return resp
            problem = f"сервер перегружен или недоступен (HTTP {resp.status_code})"
            retry_after = _retry_after(resp)
            if resp.status_code == 429 or retry_after:
                self.throttle.cool_down(self.host, min(retry_after or 30.0, MAX_RETRY_AFTER))
        raise ServerBusyError(f"{self.host}: {problem}")

    async def _get_json(self, path: str, params: dict | list | None = None):
        resp = await self._request("GET", path, params=params)
        if resp.status_code == 401:
            raise OptimizerError("Сессия не принята сервером (401)")
        if resp.status_code >= 400:
            raise OptimizerError(f"Ошибка API {path}: HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise OptimizerError(f"Сервер вернул не JSON на {path}") from None

    async def login(self) -> dict:
        resp = await self._request(
            "POST", "/api/auth/login",
            json={"email": self.login_name, "password": self.password},
        )
        if resp.status_code in (400, 401, 403):
            detail = _detail(resp)
            raise OptimizerError(f"Неверный логин или пароль{': ' + detail if detail else ''}")
        if resp.status_code >= 400:
            raise OptimizerError(f"Не удалось войти: HTTP {resp.status_code} {_detail(resp)}".strip())
        try:
            data = resp.json()
            self.token = data["access_token"]
        except (ValueError, KeyError):
            raise OptimizerError("Сайт ответил, но это не похоже на Оптимайзер (нет токена)") from None
        self.user = data.get("user") or {}
        return self.user

    async def default_period(self) -> str:
        data = await self._get_json("/api/default-period")
        period = data.get("period") if isinstance(data, dict) else None
        return period or datetime.now().strftime("%Y-%m")

    async def branches(self) -> list[dict]:
        data = await self._get_json("/api/branches")
        if not isinstance(data, list):
            raise OptimizerError("Сайт вернул список салонов в неожиданном виде")
        return [
            {"id": b.get("id"), "name": b.get("name") or b.get("id"), "is_active": b.get("is_active", True)}
            for b in data if isinstance(b, dict) and b.get("id")
        ]

    @staticmethod
    def _params(period: str, branch_ids: list[str] | None) -> list[tuple[str, str]]:
        return [("period", period), *(("branch_guids", b) for b in branch_ids or [])]

    async def kpi(self, period: str, branch_ids: list[str] | None = None) -> dict:
        data = await self._get_json("/api/kpi", params=self._params(period, branch_ids))
        if not isinstance(data, dict):
            raise OptimizerError("Сайт вернул показатели в неожиданном виде")
        return data

    async def monthly_progress(self, period: str, branch_ids: list[str] | None = None) -> dict | None:
        """Sales plan progress. Optional: an error here must not fail the whole collection."""
        try:
            data = await self._get_json("/api/monthly-progress", params=self._params(period, branch_ids))
        except ServerBusyError:
            raise
        except OptimizerError:
            return None
        return data if isinstance(data, dict) else None

    async def _optional(self, coro):
        """Secondary data: a missing section or no access must not fail the collection."""
        try:
            return await coro
        except ServerBusyError:
            raise
        except (OptimizerError, KeyError, TypeError, ValueError, IndexError):
            return None

    async def activity(self) -> dict | None:
        """Hours in the system ("Мониторинг активности"): previous and current week, whole team."""
        data = await self._get_json("/api/activity/weekly", params={"weeks": "2", "granularity": "week"})
        weeks = data["period"]["weeks"]
        totals = team_activity_minutes(data["rows"], len(weeks))
        return {
            "scope": "team",
            "prev_week_start": weeks[0] if len(weeks) > 1 else None,
            "prev_hours": round(totals[0] / 60, 1) if len(weeks) > 1 else None,
            "week_start": weeks[-1],
            "hours": round(totals[-1] / 60, 1),
        }

    async def tasks_week(self, week_start: date) -> dict:
        return await self._get_json("/api/tasks/weekly", params={"week_start": week_start.isoformat()})

    @staticmethod
    async def task_progress(data: dict | None) -> dict | None:
        if data is None:
            return None
        p = data.get("progress") or {}
        return {
            "week_start": data.get("week_start"),
            "label": data.get("week_label"),
            "done": int(p.get("completed_tasks") or 0),
            "total": int(p.get("total_tasks") or 0),
        }

    async def task_recordings(self, data: dict, as_of: date | None = None) -> int | None:
        """Count development tasks with an uploaded meeting recording, once per task."""
        tasks = {task["id"]: task for day in data["days"] for task in day["tasks"]
                 if task.get("task_category", "development") != "organizational"}
        count = 0
        for task_id in tasks:
            resp = await self._request("GET", f"/api/tasks/weekly/{quote(task_id, safe='')}/recording")
            if resp.status_code == 404:
                continue
            if resp.status_code >= 400:
                raise OptimizerError(f"Не удалось проверить записи задач (HTTP {resp.status_code})")
            try:
                recording = resp.json()
            except ValueError:
                raise OptimizerError("Не удалось прочитать наличие записи задачи") from None
            if recording is None:
                continue
            if not isinstance(recording, dict) or not recording.get("status"):
                raise OptimizerError("Неожиданный ответ при проверке записи задачи")
            if as_of is not None:
                created_at = recording.get("created_at")
                if not created_at:
                    return None
                uploaded = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                if uploaded.astimezone().date() > as_of:
                    continue
            count += 1
        return count

    async def daily_tasks(self, at: datetime, weeks: list[dict | None]) -> dict:
        pending = await self._optional(self._get_json("/api/tasks/pending"))
        if not isinstance(pending, list) or not all(isinstance(week, dict) for week in weeks):
            return {}
        by_id = {task["id"]: task for week in weeks for day in week["days"] for task in day["tasks"]}
        by_id.update((task["id"], task) for task in pending)
        created = [
            task for task in by_id.values()
            if datetime.fromisoformat(task["created_at"].replace("Z", "+00:00")).astimezone(at.tzinfo).date() == at.date()
        ]
        return {
            "tasks_created": len(created),
            "analysis_tasks": sum(task["source"] in {
                "analysis_asis", "analysis_edited", "shift_asis", "shift_edited", "trends_asis", "trends_edited",
            } for task in created),
        }

    async def shift_signals(self, branch_id: str, day: date) -> tuple[str, dict] | None:
        data = await self._get_json(f"/api/branch-overview/{quote(branch_id, safe='')}/shift",
                                    params={"date": day.isoformat()})
        if not isinstance(data, dict) or not data.get("has_data") or not isinstance(data.get("signals"), list):
            return None
        actual = date.fromisoformat(data["date"])
        if actual > day:
            return None
        signals = data["signals"]
        return actual.isoformat(), {"done": sum(bool(s.get("mark")) for s in signals), "total": len(signals)}

    async def collect_daily_signals(self, day: date, *, branches: list[dict] | None = None) -> dict | None:
        if branches is None:
            await self.login()
            branches = await self.branches()
        active = [branch for branch in branches if branch["is_active"]]
        counts = {}
        for branch in active:
            shift = await self._optional(self.shift_signals(branch["id"], day))
            if shift and shift[0] == day.isoformat():
                counts[branch["id"]] = {**shift[1], "name": branch["name"]}
        return {"branches": counts, "expected": len(active)} if counts else None

    async def badges(self) -> dict:
        """Audio badges ("Аудиобейджи"): handed out now / all active badges."""
        all_badges = await self._get_json("/api/badges")
        current = await self._get_json("/api/badge-assignments", params={"current_only": "true"})
        active = {b["id"] for b in all_badges.get("badges") or [] if b.get("is_active", True)}
        issued = {a["badge_id"] for a in current.get("assignments") or [] if not a.get("return_date")}
        return {"issued": len(issued & active), "total": len(active)}

    async def extras(self, at: datetime) -> dict:
        week_start = at.date() - timedelta(days=at.weekday())
        prev_tasks, tasks, next_tasks = [
            await self._optional(self.tasks_week(week_start + timedelta(days=offset)))
            for offset in (-7, 0, 7)
        ]
        daily = await self._optional(self.daily_tasks(at, [prev_tasks, tasks, next_tasks]))
        current_tasks = await self._optional(self.task_progress(tasks))
        if current_tasks is not None:
            current_tasks["recordings"] = await self._optional(self.task_recordings(tasks))
        return {
            "activity": await self._optional(self.activity()),
            "tasks": current_tasks,
            "tasks_prev": await self._optional(self.task_progress(prev_tasks)),
            "badges": await self._optional(self.badges()),
            **(daily or {}),
        }

    async def collect(self, period: str | None = None, *, at: datetime | None = None) -> CollectResult:
        """Log in and fetch the dashboard: totals + every branch.

        Requests are made one after another (the throttle serialises them per site).
        """
        at = at or datetime.now().astimezone()
        await self.login()
        period = period or await self.default_period()
        branches = await self.branches()
        total = await self.kpi(period)
        progress = await self.monthly_progress(period)

        rows = []
        for b in branches:
            try:
                b_kpi = await self.kpi(period, [b["id"]])
                b_kpi.pop("last_update_date", None)
                rows.append({**b, "kpi": b_kpi, "progress": await self.monthly_progress(period, [b["id"]])})
            except ServerBusyError:
                raise
            except OptimizerError as exc:
                rows.append({**b, "kpi": None, "progress": None, "error": str(exc)})

        updated = total.pop("last_update_date", None)
        extras = await self.extras(at)
        active = [b for b in branches if b["is_active"]]
        signals = {}
        yesterday = at.date() - timedelta(days=1)
        for b in active:
            shift = await self._optional(self.shift_signals(b["id"], at.date()))
            prior = None
            if not shift or shift[0] != yesterday.isoformat():
                prior = await self._optional(self.shift_signals(b["id"], yesterday))
            for day, counts in (item for item in (shift, prior) if item):
                signals.setdefault(day, {"branches": {}, "expected": len(active)})["branches"][b["id"]] = {
                    **counts, "name": b["name"],
                }
        return CollectResult(period=period, kpi=total, progress=progress, branches=rows,
                             source_updated_at=updated, extras=extras, signals=signals)


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    try:
        return float(value) if value else None
    except ValueError:
        return None


def _detail(resp: httpx.Response) -> str:
    try:
        d = resp.json().get("detail")
    except (ValueError, AttributeError):
        return ""
    if isinstance(d, str):
        return d
    if isinstance(d, list):
        return "; ".join(str(x.get("msg", x)) for x in d if isinstance(x, dict))
    return ""

