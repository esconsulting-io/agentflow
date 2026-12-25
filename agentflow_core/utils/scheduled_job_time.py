"""Time calculations shared by scheduled-job owners."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from croniter import croniter


def calculate_next_run(schedule: str, tz: str) -> datetime:
    """Return the next cron occurrence after now as an aware UTC datetime.

    ``tz`` is an IANA timezone name; an empty or blank value raises ``ValueError``.
    """
    if not tz.strip():
        raise ValueError("calculate_next_run requires a non-empty IANA timezone name")
    local_tz = timezone.utc if tz == "UTC" else ZoneInfo(tz)
    now_local = datetime.now(local_tz)
    return croniter(schedule, now_local).get_next(datetime).astimezone(timezone.utc)
