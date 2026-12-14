"""Read the same period total as Optimizer's Tariff and Expenses detail view."""
import asyncio
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlsplit

from . import db, recognition
from .collector import collector
from .local_time import SAMARA

log = logging.getLogger(__name__)


async def weekly_expenses(week: date, now: datetime) -> dict:
    through = min(week + timedelta(days=6), now.astimezone(SAMARA).date())
    params = {"date_from": week.isoformat(), "date_to": through.isoformat(),
              "granularity": "day", "group_by": "operation"}
    rows = await asyncio.to_thread(db.query, """
        SELECT id, base_url, enabled FROM app.clients ORDER BY enabled DESC, id
    """)

    async def expense(host: str, name: str) -> dict:
        item = {"name": name}
        project = next((row for row in rows if urlsplit(row["base_url"]).hostname == host), None)
        if not project:
            return {**item, "status": "missing"}
        if not project["enabled"]:
            return {**item, "status": "disabled"}
        try:
            client = await collector.report_client(project["id"])
            if client.host != host:
                return {**item, "status": "missing"}
            response = await client._request("GET", "/api/tariff/breakdown", params=params)
            if response.status_code in (401, 403):
                return {**item, "status": "forbidden"}
            response.raise_for_status()
            payload = response.json()
            total = Decimal(str(payload["totals"]["total"]["total_rub"]))
            kopecks = int((total * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            return {**item, "status": "ready", "kopecks": kopecks}
        except Exception as exc:
            log.warning("Optimizer tariff breakdown failed for %s: %s", host, type(exc).__name__)
            return {**item, "status": "error"}

    projects = await asyncio.gather(*(expense(host, name) for host, name, _ in recognition.PROJECTS))
    return {"week_start": week, "through": through, "projects": projects}
