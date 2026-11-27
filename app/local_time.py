"""Business dates and times use the same zone on every host."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

SAMARA = ZoneInfo("Europe/Samara")
TIMEZONE = SAMARA.key
FIRST_SYNC = "07:00"


def now() -> datetime:
    return datetime.now(SAMARA)


def timestamp(value: str | datetime) -> datetime:
    instant = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    return instant.astimezone(SAMARA) if instant.tzinfo else instant.replace(tzinfo=SAMARA)


def day_of(value: str) -> date:
    return timestamp(value).date()


def migrated_schedule(times: list[str]) -> list[str]:
    slots = sorted(set(times))
    return [FIRST_SYNC, *(slot for slot in slots[1:] if slot > FIRST_SYNC)]
