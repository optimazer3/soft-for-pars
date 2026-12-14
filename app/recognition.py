"""Weekly recognition dates from the returned badge history. No audio downloads."""
import asyncio
import logging
from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb

from . import db
from .collector import collector
from .local_time import SAMARA

log = logging.getLogger(__name__)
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


def summarize(assignments: list, slot: date) -> dict:
    candidates = {"doctors": set(), "consultants": set()}
    cutoff = dict.fromkeys(candidates, date.min)
    for row in assignments:
        if not row["return_date"]:  # active assignments are outside the history
            continue
        role = ROLES.get(row["employee_role"].strip().lower())
        if not role:
            continue
        day = date.fromisoformat(row.get("assignment_local_date") or row["assignment_date"][:10])
        if day >= slot:
            continue
        uploaded = row["audio_uploaded"]
        state = row.get("analysis_state")
        if state is None:
            state = ("analyzed" if row["processed"] else "queued") if uploaded else "no_audio"
        if state and state != "queued":
            cutoff[role] = max(cutoff[role], day)
        elif uploaded:
            candidates[role].add(day)

    result = {}
    for role, days in candidates.items():
        dates = sorted(day for day in days if day > cutoff[role])
        result[role] = {"dates": [day.isoformat() for day in dates],
                        "span": (slot - dates[0]).days if dates else 0}
    return result


def week_start(now: datetime) -> datetime:
    local = now.astimezone(SAMARA)
    sunday = local.date() - timedelta(days=(local.weekday() + 1) % 7)
    start = datetime.combine(sunday, time(11), SAMARA)
    return start if start <= local else start - timedelta(days=7)


def projects(now):
    start = week_start(now)
    rows = db.query("""
        SELECT c.id, c.base_url, c.enabled, r.slot, r.host, r.checked_at, r.result
        FROM app.clients c LEFT JOIN app.recognition_reports r ON r.client_id=c.id
          AND r.slot IN (%s, %s)
        ORDER BY c.enabled DESC, c.id
    """, (start.date(), start.date() + timedelta(days=1)))
    for host, name, offset in PROJECTS:
        slot = start + timedelta(days=offset)
        client = next((r for r in rows if urlsplit(r["base_url"]).hostname == host), None)
        item = dict(name=name, host=host, slot=slot, status="waiting")
        if not client:
            item["status"] = "missing"
        elif not client["enabled"]:
            item["status"] = "disabled"
        elif slot <= now:
            item.update(id=client["id"], status="pending")
            if client["slot"] == slot.date() and client["host"] == host:
                item.update(checked_at=client["checked_at"], result=client["result"],
                            status="ready" if client["result"] is not None else "error")
        yield item


def report(now):
    return {"projects": list(projects(now)), "enabled": db.get_settings()["schedule_enabled"]}


async def collect(now):
    for item in await asyncio.to_thread(lambda: list(projects(now))):
        if item["status"] == "error":
            if now - item["checked_at"] < timedelta(minutes=15):
                continue
        elif item["status"] != "pending":
            continue
        slot = item["slot"].date()
        try:
            client = await collector.report_client(item["id"])
            if client.host != item["host"]:
                continue
            data = await client._get_json("/api/badge-assignments", {"current_only": "false"})
            result = summarize(data["assignments"], slot)
        except Exception as exc:
            log.warning("Badge history failed for %s: %s", item["host"], type(exc).__name__)
            result = None
        await asyncio.to_thread(db.execute, """
            INSERT INTO app.recognition_reports (client_id, slot, host, result)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (client_id, slot) DO UPDATE SET
                checked_at=now(), host=excluded.host, result=excluded.result
            WHERE recognition_reports.result IS NULL OR recognition_reports.host <> excluded.host
        """, (item["id"], slot, item["host"], Jsonb(result) if result is not None else None))
        log.info("Recognition %s for %s: %s", slot, item["host"], "ready" if result else "failed")


async def run_loop():
    while True:
        try:
            if (await asyncio.to_thread(db.get_settings)).get("schedule_enabled"):
                await collect(db.now())
        except Exception:
            log.exception("Weekly recognition collection failed")
        await asyncio.sleep(30)
