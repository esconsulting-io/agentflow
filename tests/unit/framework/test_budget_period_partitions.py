"""The partitioned budget tables have no default partition, so coverage is load-bearing."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from framework.budget.partitions import (
    MAX_PARTITION_MONTHS_PER_CALL,
    ensure_budget_period_partitions_in_session,
    ensure_current_budget_period_partitions_in_session,
    month_start,
    next_month_start,
)


class _RecordingSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, statement, parameters=None):
        self.calls.append((str(statement), dict(parameters or {})))
        return None


def test_month_start_normalises_dates_and_aware_datetimes() -> None:
    assert month_start(date(2026, 4, 27)) == date(2026, 4, 1)
    assert month_start(datetime(2026, 4, 1, 0, 30, tzinfo=timezone.utc)) == date(2026, 4, 1)
    # A late-UTC-evening local timestamp must not roll into the next month.
    assert month_start(datetime(2026, 5, 1, 1, 0, tzinfo=timezone.utc)) == date(2026, 5, 1)


def test_next_month_start_crosses_the_year_boundary() -> None:
    assert next_month_start(date(2026, 11, 5)) == date(2026, 12, 1)
    assert next_month_start(date(2026, 12, 5)) == date(2027, 1, 1)


@pytest.mark.asyncio
async def test_ensure_deduplicates_months_into_one_ordered_round_trip() -> None:
    session = _RecordingSession()
    months = await ensure_budget_period_partitions_in_session(
        session,
        months=(
            date(2026, 7, 6),
            date(2026, 4, 27),
            datetime(2026, 4, 2, 9, 0, tzinfo=timezone.utc),
            date(2026, 5, 18),
        ),
    )
    assert months == (date(2026, 4, 1), date(2026, 5, 1), date(2026, 7, 1))
    assert len(session.calls) == 1
    statement, parameters = session.calls[0]
    assert "ensure_budget_period_partitions" in statement
    # asyncpg binds a ``date[]`` from real date objects, never ISO strings.
    assert parameters["months"] == [date(2026, 4, 1), date(2026, 5, 1), date(2026, 7, 1)]


@pytest.mark.asyncio
async def test_ensure_is_a_no_op_without_months() -> None:
    session = _RecordingSession()
    assert await ensure_budget_period_partitions_in_session(session, months=()) == ()
    assert session.calls == []


@pytest.mark.asyncio
async def test_ensure_refuses_an_unbounded_ddl_batch() -> None:
    session = _RecordingSession()
    months = [date(2000 + index // 12, index % 12 + 1, 1) for index in range(MAX_PARTITION_MONTHS_PER_CALL + 1)]
    with pytest.raises(ValueError, match="budget partition months"):
        await ensure_budget_period_partitions_in_session(session, months=months)
    assert session.calls == []


@pytest.mark.asyncio
async def test_current_coverage_requests_this_month_and_the_next() -> None:
    session = _RecordingSession()
    months = await ensure_current_budget_period_partitions_in_session(session)
    today = datetime.now(timezone.utc).date().replace(day=1)
    assert months == (today, next_month_start(today))
