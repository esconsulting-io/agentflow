"""
Datetime utilities for consistent timezone handling.

The codebase has a mix of TIMESTAMP WITHOUT TIME ZONE and TIMESTAMPTZ columns.
Use utc_now_naive() for naive columns and utc_now_aware() for TIMESTAMPTZ.
"""

from datetime import date, datetime, timezone
import logging
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


def utc_now_naive() -> datetime:
    """Return current UTC time as a naive datetime (no tzinfo).

    Use this for database columns defined as TIMESTAMP WITHOUT TIME ZONE.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_now_aware() -> datetime:
    """Return current UTC time as a timezone-aware datetime.

    Use this for database columns defined as TIMESTAMPTZ / DateTime(timezone=True).
    Mixing naive values into TIMESTAMPTZ columns produces inconsistent comparisons
    with other rows populated via server_default=func.now().
    """
    return datetime.now(timezone.utc)


def as_utc_naive(value: datetime) -> datetime:
    """Return ``value`` normalized for TIMESTAMP WITHOUT TIME ZONE UTC columns."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def as_utc_aware(value: datetime) -> datetime:
    """Return ``value`` normalized for TIMESTAMPTZ / DateTime(timezone=True) columns.

    Naive inputs are treated as UTC (the codebase's naive datetimes are always
    UTC wall-clock). This is the canonical rule at every timestamptz boundary:
    bind an aware UTC datetime. The asyncpg engine encodes a naive datetime
    bound to a timestamptz column using the client's local timezone, so binding
    naive there stores the wrong instant on any non-UTC host.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def seconds_between(start: datetime, end: datetime | None = None) -> int:
    """Return whole seconds between two datetimes after UTC-naive normalization."""
    effective_end = utc_now_naive() if end is None else end
    return int((as_utc_naive(effective_end) - as_utc_naive(start)).total_seconds())


def iso_or_none(value: datetime | date | None, *, assume_utc: bool = False) -> str | None:
    """Return an ISO-8601 string for date-like values, or ``None``."""
    if value is None:
        return None
    if assume_utc and isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def format_datetime_block(moment: datetime, user_tz: str | None = None) -> str:
    """Render an XML ``<datetime>`` block for a specific moment.

    Used by both the active-turn injector (with ``datetime.now()``) and
    the history rebuilder (with each part's ``started_at``). Both pass
    ``user_tz`` when available so the LLM sees the user's local time
    alongside UTC.

    Naive datetimes are treated as UTC (the ``started_at`` column stores
    naive UTC via ``utc_now_naive``). Invalid ``user_tz`` strings fall
    through to UTC-only output with a debug log.
    """
    # Normalize to aware UTC regardless of input shape.
    moment_utc = moment.replace(microsecond=0)
    if moment_utc.tzinfo is None:
        moment_utc = moment_utc.replace(tzinfo=timezone.utc)
    else:
        moment_utc = moment_utc.astimezone(timezone.utc)

    lines: list[str] = ["<datetime>"]
    lines.append(f"  utc_iso: {moment_utc.isoformat()}")
    lines.append(f"  utc_date: {moment_utc.strftime('%Y-%m-%d')}")
    lines.append(f"  utc_time: {moment_utc.strftime('%H:%M:%S')}")
    lines.append(f"  utc_day_of_week: {moment_utc.strftime('%A')}")

    if user_tz and user_tz.strip():
        try:
            local = moment_utc.astimezone(ZoneInfo(user_tz.strip()))
            lines.append(f"  user_timezone: {user_tz.strip()}")
            lines.append(f"  user_iso: {local.isoformat()}")
            lines.append(f"  user_date: {local.strftime('%Y-%m-%d')}")
            lines.append(f"  user_time: {local.strftime('%H:%M:%S')}")
            lines.append(f"  user_day_of_week: {local.strftime('%A')}")
        except (KeyError, ValueError) as e:
            logger.debug(f"Skipping invalid user timezone {user_tz!r}: {e}")

    lines.append("</datetime>")
    return "\n".join(lines)
