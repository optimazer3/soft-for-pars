"""Runs the collection at the configured times in Samara.

If the computer was asleep or the app was closed at a scheduled time, the missed
run happens as soon as the app is running again.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from . import db
from .collector import collector
from .local_time import SAMARA, timestamp

log = logging.getLogger("scheduler")
TICK_SECONDS = 20


def _parse_times(times: list[str]) -> list[tuple[int, int]]:
    out = []
    for t in times or []:
        try:
            h, m = (int(x) for x in str(t).split(":"))
        except ValueError:
            continue
        if 0 <= h < 24 and 0 <= m < 60:
            out.append((h, m))
    return sorted(set(out))


def latest_due_slot(times: list[str], now: datetime) -> datetime | None:
    now = now.astimezone(SAMARA)
    slots = _parse_times(times)
    if not slots:
        return None
    for day_offset in (0, 1):
        day = (now - timedelta(days=day_offset)).date()
        for h, m in reversed(slots):
            slot = datetime(day.year, day.month, day.day, h, m, tzinfo=now.tzinfo)
            if slot <= now:
                return slot
    return None


def next_slot(times: list[str], now: datetime) -> datetime | None:
    now = now.astimezone(SAMARA)
    slots = _parse_times(times)
    for day_offset in (0, 1):
        day = (now + timedelta(days=day_offset)).date()
        for h, m in slots:
            slot = datetime(day.year, day.month, day.day, h, m, tzinfo=now.tzinfo)
            if slot > now:
                return slot
    return None


async def scheduler_tick(pending: dict) -> None:
    if pending:
        await asyncio.to_thread(db.set_settings, pending)
        pending.clear()
    settings = await asyncio.to_thread(db.get_settings)
    if not settings.get("schedule_enabled"):
        return
    due = latest_due_slot(settings.get("schedule_times", []), db.now())
    checkpoints = [timestamp(settings[key]) for key in ("last_scheduled_run", "schedule_changed_at")
                   if settings.get(key)]
    if not due or any(due <= checkpoint for checkpoint in checkpoints):
        return

    state = await collector.run_scheduled()
    if state is None:
        return
    slot = due.isoformat(timespec="seconds")
    result = {key: state[key] for key in ("total", "done", "failed", "skipped", "started_at", "finished_at")}
    updated = result["done"] - result["failed"] - result["skipped"]
    log.info("scheduled run for slot %s finished: updated=%s/%s, failed=%s, skipped=%s",
             slot, updated, result["total"], result["failed"], result["skipped"])
    pending.update(last_scheduled_run=slot, last_scheduled_result={**result, "updated": updated, "slot": slot})
    await asyncio.to_thread(db.set_settings, pending)
    pending.clear()


async def scheduler_loop() -> None:
    pending = {}
    while True:
        try:
            await scheduler_tick(pending)
        except Exception:  # noqa: BLE001 - the loop must never die
            log.exception("scheduler tick failed")
        await asyncio.sleep(TICK_SECONDS)

