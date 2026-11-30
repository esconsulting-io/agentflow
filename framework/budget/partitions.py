"""Deterministic monthly partition coverage for the budget and rollup tables.

``ensure_budget_period_partitions`` is created by migration 0195 and creates
every partitioned budget table's monthly child for one month.  It is a pure
``CREATE TABLE IF NOT EXISTS`` helper, so calling it again for a month that is
already covered is free.

The migration only seeds the current and next month.  Two writers need months
outside that window: the activation backfill replays historical usage days, and
live admission keeps writing after the seeded window elapses.  Both call in
here so a missing partition is created on demand instead of failing closed.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Iterable

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# Guards a caller that derives months from untrusted or corrupted usage days:
# creating an unbounded number of partitions in one transaction would hold
# ``ACCESS EXCLUSIVE`` on every parent table for as long as it took.
MAX_PARTITION_MONTHS_PER_CALL = 120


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


async def ensure_budget_period_partitions_in_session(
    session: Any,
    *,
    months: Iterable[date | datetime],
) -> tuple[date, ...]:
    """Ensure every partitioned budget table covers each requested month.

    Returns the distinct month starts that were requested, in ascending order.
    """

    requested = sorted({month_start(value) for value in months})
    if not requested:
        return ()
    if len(requested) > MAX_PARTITION_MONTHS_PER_CALL:
        raise ValueError(
            f"cannot ensure more than {MAX_PARTITION_MONTHS_PER_CALL} budget partition months in one call, "
            f"got {len(requested)}"
        )
    await session.execute(
        sa.text(
            """
            SELECT ensure_budget_period_partitions(month)
            FROM unnest(CAST(:months AS date[])) AS month
            """
        ).bindparams(sa.bindparam("months", type_=postgresql.ARRAY(sa.Date))),
        {"months": list(requested)},
    )
    return tuple(requested)


async def ensure_current_budget_period_partitions_in_session(session: Any) -> tuple[date, ...]:
    """Keep the current and next month covered ahead of the month boundary."""

    current = month_start(datetime.now(timezone.utc))
    return await ensure_budget_period_partitions_in_session(
        session,
        months=(current, next_month_start(current)),
    )


__all__ = [
    "MAX_PARTITION_MONTHS_PER_CALL",
    "ensure_budget_period_partitions_in_session",
    "ensure_current_budget_period_partitions_in_session",
    "month_start",
    "next_month_start",
    "next_month_reset_utc",
]
