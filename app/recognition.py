"""Weekly recognition dates from the returned badge history. No audio downloads."""
import asyncio
import logging
from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb

from . import db
from .collector import collector
from .local_time import SAMARA
from .optimizer import ServerBusyError

log = logging.getLogger(__name__)
REPORT_VERSION = 2
HISTORY_WEEKS = 4
_collect_lock = asyncio.Lock()
_manual_task: asyncio.Task | None = None
_manual_status: dict | None = None
# Order in the operator's list. Offset from Sunday, 11:00 Samara.
PROJECTS = (
    ("imoptika.optmzr.ru", "Имидж", 0),
    ("odv-tambov.optmzr.ru", "ОДВ Тамбов", 1),
    ("sfera-optic.optmzr.ru", "Сфера", 1),
    ("nadin.optmzr.ru", "Надин", 1),
    ("medoptika.optmzr.ru", "МедОптика", 1),
    ("familyoptics.optmzr.ru", "Семейная Оптика", 1),
)
WEDNESDAY_PROJECTS = {"imoptika.optmzr.ru", "nadin.optmzr.ru"}
ROLES = {"врач": "doctors", "doctor": "doctors",
         "консультант": "consultants", "consultant": "consultants"}


def summarize_dates(dates: list[date], through: date) -> dict:
    return {"dates": [day.isoformat() for day in dates],
            "span": (through - dates[0]).days + 1 if dates else 0}


def summarize(assignments: list, start: date, through: date) -> dict:
    candidates = {"doctors": set(), "consultants": set()}
    cutoff = dict.fromkeys(candidates, date.min)
    for row in assignments:
        if not row["return_date"]:  # active assignments are outside the history
            continue
        role = ROLES.get(row["employee_role"].strip().lower())
        if not role:
            continue
        day = date.fromisoformat(row.get("assignment_local_date") or row["assignment_date"][:10])
        if not start <= day <= through:
            continue
        uploaded = row["audio_uploaded"]
        state = row.get("analysis_state")
        if state is None:
            state = ("analyzed" if row["processed"] else "queued") if uploaded else "no_audio"
        if state == "analyzed":
            cutoff[role] = max(cutoff[role], day)
        elif state == "queued" and uploaded:
            candidates[role].add(day)

    result = {}
    for role, days in candidates.items():
        dates = sorted(day for day in days if day > cutoff[role])
        result[role] = summarize_dates(dates, through)
    return result


def latest_sunday_slot(now: datetime) -> datetime:
    local = now.astimezone(SAMARA)
    sunday = local.date() - timedelta(days=(local.weekday() + 1) % 7)
    start = datetime.combine(sunday, time(11), SAMARA)
    return start if start <= local else start - timedelta(days=7)


def available_weeks(now: datetime) -> list[date]:
    today = now.astimezone(SAMARA).date()
    current = today - timedelta(days=today.weekday())
    return [current - timedelta(weeks=i) for i in range(HISTORY_WEEKS + 1)]


def collection_sundays(now: datetime) -> tuple[datetime, ...]:
    latest = latest_sunday_slot(now)
    upcoming = latest + timedelta(weeks=1)
    # From Wednesday at 11:00, the in-progress week is also due for collection.
    if upcoming - timedelta(days=4) <= now:
        return latest, upcoming
    return (latest,)


def saved_period(row: dict) -> tuple[date, date]:
    result = row["result"]
    stored_through = (date.fromisoformat(result["through"]) if "through" in result
                      else row["slot"] - timedelta(days=1))
    yesterday = row["checked_at"].astimezone(SAMARA).date() - timedelta(days=1)
    return stored_through, min(stored_through, yesterday)


def saved_report_rank(row: dict) -> tuple:
    stored_through, through = saved_period(row)
    return through, stored_through == through, row["checked_at"]


def projects(now, sunday, enabled):
    start = sunday.date() - timedelta(days=6)
    week_key = start.isoformat()
    monday = sunday + timedelta(days=1)
    wednesday = sunday - timedelta(days=4)
    rows = db.query("""
        SELECT c.id, c.base_url, c.enabled, r.slot, r.host, r.checked_at, r.result
        FROM app.clients c LEFT JOIN app.recognition_reports r ON r.client_id=c.id
          AND r.slot IN (%s, %s, %s)
        ORDER BY c.enabled DESC, c.id
    """, (wednesday.date(), sunday.date(), monday.date()))
    for host, name, offset in PROJECTS:
        slot = sunday if offset == 0 and now < monday else monday
        if host in WEDNESDAY_PROJECTS and wednesday <= now < slot:
            slot = wednesday
        through = slot.date() - timedelta(days=1)
        client = next((r for r in rows if urlsplit(r["base_url"]).hostname == host), None)
        item = dict(name=name, host=host, slot=slot, through=through, status="waiting")
        if not client:
            item["status"] = "missing"
        elif not client["enabled"]:
            item["status"] = "disabled"
        else:
            item["id"] = client["id"]
            reports = {}
            for row in rows:
                report = row["result"] if row["id"] == client["id"] and row.get("host") == host else None
                if report and report.get("week_start") == week_key and report.get("version") == REPORT_VERSION:
                    reports[row["slot"]] = row
            scheduled = reports.get(slot.date())
            if slot <= now:
                item["status"] = "pending" if enabled else "paused"
                if scheduled and scheduled["checked_at"] >= slot:
                    result = scheduled["result"]
                    if "status" in result:
                        if enabled:
                            item.update(checked_at=scheduled["checked_at"], status=result["status"])
                    else:
                        item["status"] = "ready"

            # Keep displaying the best available result while the scheduled refresh is pending.
            successful = [row for row in reports.values() if "doctors" in row["result"]]
            if successful:
                saved = max(successful, key=saved_report_rank)
                result = saved["result"]
                stored_through, through = saved_period(saved)
                if through < stored_through:
                    # Older manual snapshots could include their collection day.
                    result = {**result, "through": through.isoformat()}
                    for role in ("doctors", "consultants"):
                        days = [date.fromisoformat(day) for day in result[role]["dates"]]
                        result[role] = summarize_dates([day for day in days if day <= through], through)
                item.update(result=result, result_through=through.isoformat() if through >= start else None,
                            preliminary=result.get("preliminary", saved["slot"] == sunday.date()))
                if item["status"] == "waiting":
                    item["status"] = "ready"
        yield item


def report(now, week: date | None = None):
    weeks = available_weeks(now)
    if week is None:
        week = collection_sundays(now)[-1].date() - timedelta(days=6)
    sunday = datetime.combine(week + timedelta(days=6), time(11), SAMARA)
    enabled = db.get_settings()["schedule_enabled"]
    items = list(projects(now, sunday, enabled))
    if week < latest_sunday_slot(now).date() - timedelta(days=6):
        for item in items:
            if item["status"] in {"pending", "paused", "error", "loading"}:
                item["status"] = "ready" if "result" in item else "no_report"
    return {"week_start": week, "week_end": sunday.date(), "weeks": weeks,
            "projects": items, "enabled": enabled, "manual": _manual_status}


async def refresh_project(item, start, through, now, manual=False):
    slot = item["slot"]
    try:
        assignments = []
        if start <= through:
            client = await collector.report_client(item["id"])
            if client.host != item["host"]:
                return False
            data = await client._get_json("/api/badge-assignments", {"current_only": "false"})
            assignments = data["assignments"]
        result = summarize(assignments, start, through)
    except ServerBusyError:
        log.info("Optimizer unavailable during recognition collection for %s", item["host"])
        result = {"status": "loading"}
    except Exception as exc:
        log.warning("Badge history failed for %s: %s", item["host"], type(exc).__name__)
        result = {"status": "error"}
    if "status" in result and manual:
        return False
    result.update(week_start=start.isoformat(), version=REPORT_VERSION)
    if "status" not in result:
        result.update(through=through.isoformat(), preliminary=now.astimezone(SAMARA).date() <= start + timedelta(days=6))
    await asyncio.to_thread(db.execute, """
        INSERT INTO app.recognition_reports (client_id, slot, host, checked_at, result)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (client_id, slot) DO UPDATE SET
            checked_at=excluded.checked_at, host=excluded.host,
            result=CASE
                WHEN excluded.result ? 'status'
                   AND recognition_reports.host = excluded.host
                   AND recognition_reports.result->>'week_start' = excluded.result->>'week_start'
                   AND recognition_reports.result->'version' = excluded.result->'version'
                THEN recognition_reports.result || excluded.result
                ELSE excluded.result END
        WHERE %s OR recognition_reports.host <> excluded.host
           OR recognition_reports.result->>'week_start' IS DISTINCT FROM excluded.result->>'week_start'
           OR recognition_reports.result->'version' IS DISTINCT FROM excluded.result->'version'
           OR recognition_reports.result ? 'status'
           OR recognition_reports.checked_at < %s
    """, (item["id"], slot.date(), item["host"], now, Jsonb(result), manual, slot))
    log.info("Recognition %s for %s: %s", slot.date(), item["host"], result.get("status", "ready"))
    return "status" not in result


async def collect(now):
    for sunday in collection_sundays(now):
        start = sunday.date() - timedelta(days=6)
        items = await asyncio.to_thread(lambda: list(projects(now, sunday, True)))
        for item in items:
            if item["status"] in {"error", "loading"}:
                delay = 2 if item["status"] == "loading" else 15
                if now - item["checked_at"] < timedelta(minutes=delay):
                    continue
            elif item["status"] != "pending":
                continue
            await refresh_project(item, start, item["through"], now)


async def collect_manually(week: date, state: dict) -> None:
    try:
        async with _collect_lock:
            now = db.now()
            if week not in available_weeks(now):
                state["error"] = "Неделя вышла из архива"
                return
            end = week + timedelta(days=6)
            sunday = datetime.combine(end, time(11), SAMARA)
            yesterday = now.astimezone(SAMARA).date() - timedelta(days=1)
            through = min(end, yesterday)
            items = await asyncio.to_thread(lambda: list(projects(now, sunday, False)))
            for item in items:
                if "id" not in item:
                    continue
                # The Monday slot holds the full report. Automatic collection still runs when due.
                item["slot"] = sunday + timedelta(days=1)
                ok = await refresh_project(item, week, through, now, manual=True)
                state["updated" if ok else "failed"] += 1
    except Exception:
        log.exception("Manual recognition collection failed")
        state["error"] = "Не удалось обновить данные"
    finally:
        state["running"] = False


def start_manual(week: date) -> dict | None:
    global _manual_task, _manual_status
    if _manual_task and not _manual_task.done():
        return None
    _manual_status = {"week": week.isoformat(), "running": True, "updated": 0, "failed": 0}
    _manual_task = asyncio.create_task(collect_manually(week, _manual_status))
    return _manual_status.copy()


async def stop_manual():
    if _manual_task and not _manual_task.done():
        _manual_task.cancel()
        await asyncio.gather(_manual_task, return_exceptions=True)


def prune_reports(oldest_week: date):
    # The final report is filed on the Monday after its reporting week.
    db.execute("DELETE FROM app.recognition_reports WHERE slot <= %s", (oldest_week,))


async def run_loop():
    pruned_through = None
    while True:
        try:
            async with _collect_lock:
                now = db.now()
                oldest = available_weeks(now)[-1]
                if oldest != pruned_through:
                    await asyncio.to_thread(prune_reports, oldest)
                    pruned_through = oldest
                if (await asyncio.to_thread(db.get_settings)).get("schedule_enabled"):
                    await collect(now)
        except Exception:
            log.exception("Weekly recognition collection failed")
        await asyncio.sleep(30)
