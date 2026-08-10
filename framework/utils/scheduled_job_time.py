"""Time calculations shared by scheduled-job owners."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from croniter import croniter


def calculate_next_run(schedule: str, tz: str) -> datetime:
    """Return the next cron occurrence after now as an aware UTC datetime."""
    local_tz = ZoneInfo(tz) if tz and tz != "UTC" else timezone.utc
    now_local = datetime.now(local_tz)
    return croniter(schedule, now_local).get_next(datetime).astimezone(timezone.utc)
