"""HTTP API + static frontend."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import date, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .env import load_env

load_env()

from . import auth, db  # noqa: E402
from .collector import CooldownError, collector
from .detail_cache import TaskReport, detail_reports
from .details import TASK_DETAILS, collect_report, signal_details
from .local_time import FIRST_SYNC
from .metrics import MetricOverrides, display_snapshot, needs_report, summary_snapshot
from .optimizer import OptimizerError, normalize_base_url
from .scheduler import next_slot, scheduler_loop
from . import recognition, recognition_expenses

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# KPI metrics shown on the dashboard (the rest of the summary comes from progress/extras).
KEY_METRICS = ["sales_amount", "average_check", "selection_to_own_order", "vtl_orders_count"]


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    auth.ensure_accounts()
    db.prune_logs()
    db.execute("UPDATE app.clients SET last_status = 'error', last_error = 'Сбор прерван' "
               "WHERE last_status = 'running'")
    db.prune_snapshots(int(db.get_settings().get("snapshot_retention_days") or 7))
    task = asyncio.create_task(scheduler_loop())
    weekly = asyncio.create_task(recognition.run_loop())
    yield
    task.cancel()
    weekly.cancel()
    await asyncio.gather(task, weekly, return_exceptions=True)
    await recognition.stop_manual()
    await collector.close()
    db.close()


app = FastAPI(title="Optimizer Dashboard", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

PUBLIC_API = {"/api/auth/login", "/api/auth/me"}


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def audit(request: Request, action: str, target: str | None = None, details: dict | None = None) -> None:
    """Write an action of the signed-in user to the log (blocking call: use from sync code/threads)."""
    user = getattr(request.state, "user", None) or {}
    auth.log_event(user.get("login"), action, target, ip=client_ip(request),
                   ua=request.headers.get("user-agent"), details=details)


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Every /api/* call needs a valid session (except login itself); /api/admin/* needs an admin."""
    path = request.url.path
    request.state.user = None
    if path.startswith("/api/") and path not in PUBLIC_API:
        user = await asyncio.to_thread(auth.parse_session, request.cookies.get(auth.COOKIE_NAME))
        if not user:
            return JSONResponse({"detail": "Требуется вход"}, status_code=401)
        if path.startswith("/api/admin/") and user["role"] != "admin":
            return JSONResponse({"detail": "Раздел доступен только администратору"}, status_code=403)
        request.state.user = user
        await asyncio.to_thread(auth.touch, user["sid"])
    return await call_next(request)


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    """Database hiccups and bugs: log the details, show the user a calm message."""
    logging.getLogger("app").exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse({"detail": "Сервис временно недоступен. Попробуйте ещё раз чуть позже."}, status_code=503)


# ---------- auth ----------

class LoginIn(BaseModel):
    login: str = Field(max_length=100)
    password: str = Field(max_length=200)
    remember: bool = True


def send_cookie(request: Request, response: Response, value: str, remember: bool) -> None:
    response.set_cookie(
        auth.COOKIE_NAME, value, max_age=auth.COOKIE_MAX_AGE if remember else None, httponly=True,
        samesite="lax", secure=request.url.scheme == "https", path="/",
    )


@app.post("/api/auth/login")
async def login(body: LoginIn, request: Request, response: Response):
    ip = client_ip(request)
    ua = request.headers.get("user-agent")
    locked = auth.lock_remaining(ip)
    if locked:
        raise HTTPException(429, f"Слишком много неудачных попыток. Попробуйте через {locked} с")
    user = await asyncio.to_thread(auth.check_credentials, body.login, body.password)
    if not user:
        await asyncio.sleep(0.6)  # slows down guessing
        lock = auth.register_failure(ip)
        await asyncio.to_thread(auth.log_event, None, "login_failed", body.login.strip()[:100] or None,
                                ip=ip, ua=ua, details={"locked_for": lock} if lock else None)
        if lock:
            raise HTTPException(429, f"Слишком много неудачных попыток. Вход заблокирован на {lock} с")
        raise HTTPException(401, "Неверный логин или пароль")
    auth.register_success(ip)

    def _start() -> str:
        cookie = auth.start_session(user, body.remember, ip, ua)
        db.execute("UPDATE app.users SET last_login_at = now() WHERE id = %s", (user["id"],))
        auth.log_event(user["login"], "login", None, ip=ip, ua=ua)
        return cookie

    send_cookie(request, response, await asyncio.to_thread(_start), body.remember)
    return {"login": user["login"], "role": user["role"]}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    user = request.state.user
    auth.end_session(user["sid"], "logout")
    audit(request, "logout")
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/auth/me")
def me(request: Request, response: Response):
    cookie = request.cookies.get(auth.COOKIE_NAME)
    user = auth.parse_session(cookie)
    if not user:
        raise HTTPException(401, "Требуется вход")
    auth.touch(user["sid"])
    if user["remember"]:  # renew the cookie on every visit, so "remember me" never runs out
        send_cookie(request, response, cookie, True)
    return {"login": user["login"], "role": user["role"], "sid": user["sid"]}


# ---------- models ----------

class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    base_url: str
    login: str = Field(min_length=1)
    password: str | None = None  # empty on edit = keep the old one
    enabled: bool = True
    notes: str = ""

    @field_validator("name", "login", "notes")
    @classmethod
    def strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("base_url")
    @classmethod
    def url(cls, v: str) -> str:
        try:
            return normalize_base_url(v)
        except OptimizerError as exc:
            raise ValueError(str(exc)) from None


class TestIn(BaseModel):
    base_url: str | None = None
    login: str | None = None
    password: str | None = None
    client_id: int | None = None


class SettingsIn(BaseModel):
    schedule_enabled: bool
    schedule_times: list[str]
    concurrency: int = Field(ge=1, le=5)
    request_interval_ms: int = Field(ge=200, le=5000)
    cooldown_min: int = Field(ge=0, le=180)
    snapshot_retention_days: int = Field(ge=1, le=90)

    @field_validator("schedule_times")
    @classmethod
    def times(cls, v: list[str]) -> list[str]:
        out = []
        for t in v:
            try:
                parsed = datetime.strptime(t.strip(), "%H:%M")
            except ValueError:
                raise ValueError(f"Неверное время: {t}") from None
            time = parsed.strftime("%H:%M")
            if time < FIRST_SYNC:
                raise ValueError(f"Первое обновление в {FIRST_SYNC} по Самаре")
            out.append(time)
        return sorted({FIRST_SYNC, *out})


# ---------- helpers ----------

CLIENT_COLUMNS = ("id, name, base_url, login, enabled, notes, created_at, updated_at, "
                  "last_sync_at, last_status, last_error")


def public_client(row: dict) -> dict:
    row = dict(row)
    row.pop("password_enc", None)
    row.pop("password", None)
    return row


def get_client_or_404(client_id: int) -> dict:
    row = db.query_one(f"SELECT {CLIENT_COLUMNS} FROM app.clients WHERE id = %s", (client_id,))
    if not row:
        raise HTTPException(404, "Клиент не найден")
    return public_client(row)


# ---------- clients ----------

@app.get("/api/clients")
def list_clients():
    return [public_client(r) for r in db.query(f"SELECT {CLIENT_COLUMNS} FROM app.clients ORDER BY lower(name)")]


@app.get("/api/clients/{client_id}")
def get_client(client_id: int):
    return get_client_or_404(client_id)


@app.post("/api/clients", status_code=201)
def create_client(body: ClientIn, request: Request):
    if not body.password:
        raise HTTPException(422, "Укажите пароль")
    row = db.query_one(
        "INSERT INTO app.clients(name, base_url, login, password, enabled, notes) "
        "VALUES(%s, %s, %s, %s, %s, %s) RETURNING id",
        (body.name, body.base_url, body.login, body.password, body.enabled, body.notes),
    )
    audit(request, "client_created", body.name)
    return get_client_or_404(row["id"])


@app.put("/api/clients/{client_id}")
def update_client(client_id: int, body: ClientIn, request: Request):
    before = get_client_or_404(client_id)
    fields = {"name": body.name, "base_url": body.base_url, "login": body.login,
              "enabled": body.enabled, "notes": body.notes, "updated_at": db.now()}
    if body.password:
        fields["password"] = body.password
    sets = ", ".join(f"{k} = %({k})s" for k in fields)
    db.execute(f"UPDATE app.clients SET {sets} WHERE id = %(id)s", {**fields, "id": client_id})
    changed = [k for k in ("name", "base_url", "login", "enabled", "notes") if before.get(k) != fields[k]]
    if body.password:
        changed.append("password")
    if changed:
        audit(request, "client_updated", body.name, {"fields": changed})
    return get_client_or_404(client_id)


@app.delete("/api/clients/{client_id}", status_code=204)
def delete_client(client_id: int, request: Request):
    c = get_client_or_404(client_id)
    db.execute("DELETE FROM app.clients WHERE id = %s", (client_id,))
    audit(request, "client_deleted", c["name"])


@app.post("/api/clients/test")
async def test_connection(body: TestIn):
    base_url, login, password = body.base_url, body.login, body.password
    if body.client_id and not password:
        row = await asyncio.to_thread(db.query_one, "SELECT * FROM app.clients WHERE id = %s", (body.client_id,))
        if not row:
            raise HTTPException(404, "Клиент не найден")
        base_url = base_url or row["base_url"]
        login = login or row["login"]
        password = row["password"]
    if not (base_url and login and password):
        raise HTTPException(422, "Заполните адрес, логин и пароль")
    try:
        return await collector.test_connection(base_url, login, password)
    except OptimizerError as exc:
        raise HTTPException(400, str(exc)) from None


# ---------- sync ----------

@app.post("/api/clients/{client_id}/sync")
async def sync_client(client_id: int):
    await asyncio.to_thread(get_client_or_404, client_id)
    try:
        result = await collector.sync_client(client_id)
    except CooldownError as exc:
        raise HTTPException(429, str(exc)) from None
    return {**result, "client": await asyncio.to_thread(get_client_or_404, client_id)}


@app.post("/api/sync", status_code=202)
async def sync_all(request: Request):
    if not collector.state.running:
        await asyncio.to_thread(audit, request, "sync_all")
    return await collector.start_sync_all(trigger="manual")


@app.get("/api/sync/status")
def sync_status():
    return collector.status()


@app.get("/api/recognition")
def recognition_report(request: Request, week: date | None = None):
    now = db.now()
    if week is not None and week not in recognition.available_weeks(now):
        raise HTTPException(422, "Выберите неделю из архива")
    return {**recognition.report(now, week),
            "can_view_expenses": request.state.user["role"] == "admin"}


@app.post("/api/recognition/refresh", status_code=202)
async def refresh_recognition(week: date):
    if week not in recognition.available_weeks(db.now()):
        raise HTTPException(422, "Выберите неделю из архива")
    state = recognition.start_manual(week)
    if state is None:
        raise HTTPException(409, "Данные распознавания уже обновляются")
    return state


@app.get("/api/recognition/expenses")
async def recognition_expense_report(request: Request, week: date):
    if request.state.user["role"] != "admin":
        raise HTTPException(403, "Расходы доступны администратору")
    now = db.now()
    if week not in recognition.available_weeks(now):
        raise HTTPException(422, "Выберите неделю из архива")
    return await recognition_expenses.weekly_expenses(week, now)


# ---------- dashboard ----------

@app.get("/api/dashboard")
def dashboard(day: date | None = None):
    today = db.now().date()
    selected = day or today
    clients = db.query(f"SELECT {CLIENT_COLUMNS} FROM app.clients ORDER BY lower(name)")
    # Newest snapshot per client; only the key metrics travel over the network.
    snaps = {
        r["client_id"]: r for r in db.query(
            """
            SELECT DISTINCT ON (s.client_id)
                   s.client_id, s.day, s.period, s.fetched_at, s.source_updated_at, s.progress,
                   s.extras #- '{tasks,items}' #- '{tasks_prev,items}' #- '{daily_tasks_detail,items}' AS extras,
                   jsonb_array_length(s.branches) AS branches_count,
                   (SELECT coalesce(jsonb_object_agg(k, s.kpi -> k), '{}'::jsonb)
                      FROM unnest(%s::text[]) AS k WHERE s.kpi ? k) AS kpi
            FROM app.snapshots s
            WHERE (%s::date IS NULL OR s.day = %s)
            ORDER BY s.client_id, s.day DESC
            """,
            (KEY_METRICS, day, day),
        )
    }
    signals = {r["client_id"]: r for r in db.query(
        """
        SELECT DISTINCT ON (client_id) client_id, day, counts FROM app.daily_signals
        WHERE day <= %s AND (%s::date IS NULL OR day = %s)
        ORDER BY client_id, day DESC
        """, (selected, day, day)
    )}
    overrides = {r["client_id"]: r["metrics"] for r in db.query(
        "SELECT client_id, metrics FROM app.metric_overrides WHERE day = %s", (selected,)
    )}
    archives = {r["client_id"]: r["data"] for r in db.query(
        "SELECT client_id, data FROM app.historical_reports WHERE day = %s", (day,)
    )} if day and day < today else {}
    out = []
    for c in clients:
        item = public_client(c)
        snapshot = snaps.get(c["id"])
        signal = signals.get(c["id"])
        archive = archives.get(c["id"])
        item["snapshot"] = summary_snapshot(display_snapshot(snapshot, signal, overrides.get(c["id"]), selected, archive))
        item["signals_complete"] = db.signals_complete(signal)
        item["needs_report"] = bool(day and needs_report(snapshot, signal, archive))
        out.append(item)
    s = db.get_settings()
    nxt = next_slot(s["schedule_times"], db.now()) if s["schedule_enabled"] else None
    return {
        "clients": out,
        "key_metrics": KEY_METRICS,
        "today": today,
        "sync": collector.status(),
        "next_run": nxt.isoformat(timespec="minutes") if nxt else None,
    }


@app.get("/api/clients/{client_id}/snapshot")
def client_snapshot(client_id: int, day: date | None = None):
    data = project_report(client_id, day)
    return {**data, "snapshot": summary_snapshot(data["snapshot"])}


def project_report(client_id: int, day: date | None) -> dict:
    client = get_client_or_404(client_id)
    today = db.now().date()
    selected = day or today
    signal = db.latest_signals(client_id, selected, day is not None)
    override = db.query_one("SELECT metrics FROM app.metric_overrides WHERE client_id = %s AND day = %s",
                            (client_id, selected))
    recorded = db.latest_snapshot(client_id, day)
    archive = db.historical_report(client_id, day) if day and day < today else None
    snapshot = display_snapshot(recorded, signal, (override or {}).get("metrics"), selected, archive)
    return {"client": client, "snapshot": snapshot, "key_metrics": KEY_METRICS, "today": today,
            "signals_complete": db.signals_complete(signal),
            "needs_report": bool(day and needs_report(recorded, signal, archive))}


def task_report(client_id: int, day: date | None, today: date, kind: str) -> tuple[dict, dict | None]:
    selected = day or today
    row = db.query_one(
        """
        SELECT s.day, s.fetched_at, s.extras, o.metrics, a.data -> 'extras' AS archived_extras,
               d.fingerprint, d.source_at AS detail_source_at, d.complete, d.data AS detail_data
        FROM app.clients c
        LEFT JOIN LATERAL (
            SELECT day, fetched_at, extras FROM app.snapshots
            WHERE client_id = c.id AND (%(day)s::date IS NULL OR day = %(day)s)
            ORDER BY day DESC LIMIT 1
        ) s ON true
        LEFT JOIN app.metric_overrides o ON o.client_id = c.id AND o.day = %(selected)s
        LEFT JOIN app.historical_reports a ON a.client_id = c.id AND a.day = %(archive_day)s::date
        LEFT JOIN app.detail_reports d ON d.client_id = c.id AND d.kind = %(kind)s
            AND d.day = CASE WHEN %(kind)s = 'daily_tasks_detail' THEN %(selected)s
                             ELSE COALESCE(%(day)s::date, s.day, %(selected)s) END
        WHERE c.id = %(client_id)s
        """,
        {"client_id": client_id, "day": day, "selected": selected, "kind": kind,
         "archive_day": day if day and day < today else None},
    )
    if row is None:
        raise HTTPException(404, "Клиент не найден")
    recorded = {"day": row["day"], "fetched_at": row["fetched_at"],
                "extras": row["extras"], "kpi": {}} if row["day"] else None
    snapshot = display_snapshot(recorded, None, row["metrics"], selected, {"extras": row["archived_extras"]}) or {}
    saved = ({"fingerprint": row["fingerprint"], "source_at": row["detail_source_at"],
              "complete": row["complete"], "data": row["detail_data"]}
             if row["detail_data"] is not None else None)
    return snapshot, saved


@app.get("/api/clients/{client_id}/task-details/{kind}")
async def project_task_details(client_id: int, kind: str, day: date | None = None, stream: bool = False):
    today = db.now().date()
    if kind not in TASK_DETAILS:
        raise HTTPException(404, "Неизвестный показатель задач")
    if day and day > today:
        raise HTTPException(422, "Выберите сегодняшнюю или прошедшую дату")
    snapshot, saved = await asyncio.to_thread(task_report, client_id, day, today, kind)
    selected = day or (snapshot.get("day") if kind != "daily_tasks_detail" else None) or today
    source_at = snapshot.get("fetched_at") if snapshot.get("day") == selected else None
    detail = TaskReport(client_id, kind, selected, today, snapshot.get("extras") or {}, source_at)
    if not stream:
        return await collect_report(detail_reports.updates(detail, saved))

    async def updates():
        async for update in detail_reports.updates(detail, saved):
            yield json.dumps(update, ensure_ascii=False, default=str) + "\n"
        yield '{"complete":true}\n'

    return StreamingResponse(updates(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def signal_report(client_id: int, day: date) -> tuple[list[dict] | None, dict | None]:
    row = db.query_one(
        """
        SELECT d.counts, COALESCE(s.branches, a.data -> 'branch_roster', a.data -> 'branches',
            (SELECT branches FROM app.snapshots WHERE client_id = c.id ORDER BY day DESC LIMIT 1),
            r.data -> 'branches') AS branches
        FROM app.clients c
        LEFT JOIN app.daily_signals d ON d.client_id = c.id AND d.day = %(day)s
        LEFT JOIN app.snapshots s ON s.client_id = c.id AND s.day = %(day)s
        LEFT JOIN app.historical_reports a ON a.client_id = c.id AND a.day = %(day)s
        LEFT JOIN app.detail_reports r ON r.client_id = c.id AND r.day = %(day)s AND r.kind = 'signals'
        WHERE c.id = %(client_id)s
        """,
        {"client_id": client_id, "day": day},
    )
    if row is None:
        raise HTTPException(404, "Клиент не найден")
    return row["branches"], {"counts": row["counts"]} if row["counts"] is not None else None


@app.get("/api/clients/{client_id}/signal-details/{day}")
async def project_signal_details(client_id: int, day: date):
    if day > db.now().date():
        raise HTTPException(422, "Выберите сегодняшнюю или прошедшую дату")
    branches, signal = await asyncio.to_thread(signal_report, client_id, day)
    return await signal_details(client_id, day, branches, signal)


@app.post("/api/clients/{client_id}/report/{day}")
async def update_report(client_id: int, day: date):
    if day > db.now().date():
        raise HTTPException(422, "Выберите сегодняшнюю или прошедшую дату")
    await asyncio.to_thread(get_client_or_404, client_id)
    try:
        await collector.sync_report(client_id, day)
    except OptimizerError as exc:
        raise HTTPException(502, str(exc)) from None
    return {"ok": True}


@app.post("/api/clients/{client_id}/signals/{day}")
async def update_signals(client_id: int, day: date):
    if day > db.now().date():
        raise HTTPException(422, "Выберите сегодняшнюю или прошедшую дату")
    await asyncio.to_thread(get_client_or_404, client_id)
    try:
        available = await collector.sync_daily_signals(client_id, day)
    except OptimizerError as exc:
        raise HTTPException(502, str(exc)) from None
    return {"available": available}


@app.patch("/api/clients/{client_id}/metrics/{day}", status_code=204)
def update_metrics(client_id: int, day: date, body: MetricOverrides, request: Request):
    if day > db.now().date():
        raise HTTPException(422, "Выберите сегодняшнюю или прошедшую дату")
    get_client_or_404(client_id)
    changes = body.model_dump(exclude_unset=True)
    if changes:
        db.save_metric_overrides(client_id, day, changes)
        audit(request, "metrics_changed", str(client_id), {"day": day.isoformat(), "fields": list(changes)})
    return Response(status_code=204)


# ---------- settings ----------

PUBLIC_SETTINGS = ("schedule_enabled", "schedule_times", "concurrency", "request_interval_ms",
                   "cooldown_min", "snapshot_retention_days")


@app.get("/api/settings")
def get_settings():
    s = db.get_settings()
    nxt = next_slot(s["schedule_times"], db.now()) if s["schedule_enabled"] else None
    return {**{k: s[k] for k in PUBLIC_SETTINGS}, "next_run": nxt.isoformat(timespec="minutes") if nxt else None,
            "last_scheduled_result": s.get("last_scheduled_result"), "first_schedule_time": FIRST_SYNC}


@app.put("/api/settings")
def put_settings(body: SettingsIn, request: Request):
    values = body.model_dump()
    previous = db.get_settings()
    if any(previous[key] != values[key] for key in ("schedule_enabled", "schedule_times")):
        values["schedule_changed_at"] = db.now_iso()
    db.set_settings(values)
    db.prune_snapshots(body.snapshot_retention_days)
    audit(request, "settings_changed")
    return get_settings()


# ---------- frontend ----------

class AppStatic(StaticFiles):
    """Static files that are always revalidated, so an update never mixes old and new scripts."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if path.startswith("fonts/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response


from .admin import router as admin_router  # noqa: E402

app.include_router(admin_router)

app.mount("/static", AppStatic(directory=STATIC_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

