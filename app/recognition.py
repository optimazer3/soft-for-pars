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
# Order in the operator's list. Offset from Sunday, 11:00 Samara.
PROJECTS = (
    ("imoptika.optmzr.ru", "Имидж", 0),
    ("odv-tambov.optmzr.ru", "ОДВ Тамбов", 1),
    ("sfera-optic.optmzr.ru", "Сфера", 1),
    ("nadin.optmzr.ru", "Надин", 1),
    ("medoptika.optmzr.ru", "МедОптика", 1),
    ("familyoptics.optmzr.ru", "Семейная Оптика", 1),
)
ROLES = {"врач": "doctors", "doctor": "doctors",
         "консультант": "consultants", "consultant": "consultants"}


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
        result[role] = {"dates": [day.isoformat() for day in dates],
                        "span": (through - dates[0]).days + 1 if dates else 0}
    return result


def latest_sunday_slot(now: datetime) -> datetime:
    local = now.astimezone(SAMARA)
    sunday = local.date() - timedelta(days=(local.weekday() + 1) % 7)
    start = datetime.combine(sunday, time(11), SAMARA)
    return start if start <= local else start - timedelta(days=7)


def projects(now, sunday, enabled):
    start = (sunday.date() - timedelta(days=6)).isoformat()
    monday = sunday + timedelta(days=1)
    rows = db.query("""
        SELECT c.id, c.base_url, c.enabled, r.slot, r.host, r.checked_at, r.result
        FROM app.clients c LEFT JOIN app.recognition_reports r ON r.client_id=c.id
          AND r.slot IN (%s, %s)
        ORDER BY c.enabled DESC, c.id
    """, (sunday.date(), monday.date()))
    for host, name, offset in PROJECTS:
        preliminary = offset == 0 and now < monday
        slot = sunday if preliminary else monday
        through = slot.date() - timedelta(days=1)
        client = next((r for r in rows if urlsplit(r["base_url"]).hostname == host), None)
        item = dict(name=name, host=host, slot=slot, through=through, status="waiting")
        if not client:
            item["status"] = "missing"
        elif not client["enabled"]:
            item["status"] = "disabled"
        elif slot <= now:
            item.update(id=client["id"], status="pending" if enabled else "paused")
            saved = next((r for r in rows if r["id"] == client["id"]
                          and r["slot"] == slot.date() and r["host"] == host), None)
            if saved:
                report = saved["result"] or {}
                if report.get("week_start") == start and report.get("version") == REPORT_VERSION:
                    if "doctors" in report:
                        item.update(result=report, status="ready")
                    elif enabled:
                        item.update(checked_at=saved["checked_at"], status=report["status"])
            if offset == 0 and not preliminary and item["status"] != "ready":
                previous = next((r["result"] for r in rows if r["id"] == client["id"]
                                 and r["slot"] == sunday.date() and r["host"] == host), None)
                if (previous and previous.get("week_start") == start
                        and previous.get("version") == REPORT_VERSION and "doctors" in previous):
                    item.update(result=previous, preliminary=True)
            elif preliminary and item["status"] == "ready":
                item["preliminary"] = True
        yield item


def report(now):
    sunday = latest_sunday_slot(now)
    enabled = db.get_settings()["schedule_enabled"]
    return {"week_start": sunday.date() - timedelta(days=6), "week_end": sunday.date(),
            "projects": list(projects(now, sunday, enabled)), "enabled": enabled}


async def collect(now):
    sunday = latest_sunday_slot(now)
    start = sunday.date() - timedelta(days=6)
    for item in await asyncio.to_thread(lambda: list(projects(now, sunday, True))):
        if item["status"] in {"error", "loading"}:
            delay = 2 if item["status"] == "loading" else 15
            if now - item["checked_at"] < timedelta(minutes=delay):
                continue
        elif item["status"] != "pending":
            continue
        slot = item["slot"].date()
        try:
            client = await collector.report_client(item["id"])
            if client.host != item["host"]:
                continue
            data = await client._get_json("/api/badge-assignments", {"current_only": "false"})
            result = summarize(data["assignments"], start, item["through"])
        except ServerBusyError:
            log.info("Optimizer unavailable during recognition collection for %s", item["host"])
            result = {"status": "loading"}
        except Exception as exc:
            log.warning("Badge history failed for %s: %s", item["host"], type(exc).__name__)
            result = {"status": "error"}
        result["week_start"] = start.isoformat()
        result["version"] = REPORT_VERSION
        await asyncio.to_thread(db.execute, """
            INSERT INTO app.recognition_reports (client_id, slot, host, result)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (client_id, slot) DO UPDATE SET
                checked_at=now(), host=excluded.host, result=excluded.result
            WHERE recognition_reports.host <> excluded.host
               OR recognition_reports.result->>'week_start' IS DISTINCT FROM excluded.result->>'week_start'
               OR recognition_reports.result->'version' IS DISTINCT FROM excluded.result->'version'
               OR recognition_reports.result ? 'status'
        """, (item["id"], slot, item["host"], Jsonb(result)))
        log.info("Recognition %s for %s: %s", slot, item["host"], result.get("status", "ready"))


async def run_loop():
    while True:
        try:
            if (await asyncio.to_thread(db.get_settings)).get("schedule_enabled"):
                await collect(db.now())
        except Exception:
            log.exception("Weekly recognition collection failed")
        await asyncio.sleep(30)
