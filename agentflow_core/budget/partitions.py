"""UTC calendar-month boundaries for budget periods.

The 0195 partitioned budget tables and their ``ensure_budget_period_partitions``
helper were dropped by migration 0505 (CQ-011).
"""

from __future__ import annotations

from datetime import date, datetime, timezone


def month_start(value: date | datetime) -> date:
    """Return the first UTC day of the month owning ``value``."""

    if isinstance(value, datetime):
        moment = value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
        value = moment.date()
    return value.replace(day=1)


def next_month_start(value: date) -> date:
    """Return the first day of the month after ``value``'s month."""

    start = month_start(value)
    if start.month == 12:
        return date(start.year + 1, 1, 1)
    return date(start.year, start.month + 1, 1)


def next_month_reset_utc(now: datetime | None = None) -> datetime:
    """First UTC instant of the next calendar month."""
    reference = now or datetime.now(timezone.utc)
    return datetime.combine(next_month_start(reference.date()), datetime.min.time(), tzinfo=timezone.utc)


__all__ = [
    "month_start",
    "next_month_start",
    "next_month_reset_utc",
]
