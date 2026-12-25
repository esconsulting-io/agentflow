"""UTC calendar-month boundaries for budget periods."""

from __future__ import annotations

from datetime import date, datetime, timezone

from agentflow_core.budget.partitions import month_start, next_month_reset_utc, next_month_start


def test_month_start_normalises_dates_and_aware_datetimes() -> None:
    assert month_start(date(2026, 4, 27)) == date(2026, 4, 1)
    assert month_start(datetime(2026, 4, 1, 0, 30, tzinfo=timezone.utc)) == date(2026, 4, 1)
    # A late-UTC-evening local timestamp must not roll into the next month.
    assert month_start(datetime(2026, 5, 1, 1, 0, tzinfo=timezone.utc)) == date(2026, 5, 1)


def test_next_month_start_crosses_the_year_boundary() -> None:
    assert next_month_start(date(2026, 11, 5)) == date(2026, 12, 1)
    assert next_month_start(date(2026, 12, 5)) == date(2027, 1, 1)


def test_next_month_reset_is_the_first_utc_instant_of_next_month() -> None:
    assert next_month_reset_utc(datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)) == datetime(
        2027, 1, 1, tzinfo=timezone.utc
    )
