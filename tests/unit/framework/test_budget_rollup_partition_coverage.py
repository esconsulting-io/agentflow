"""The rollup writer is the only path into the ``usage_day``-partitioned tables."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

import pytest

from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.rollups import SettledUsageEvent, apply_usage_rollups_in_session


class _RecordingSession:
    def __init__(self) -> None:
        self.statements: list[tuple[str, dict]] = []

    async def execute(self, statement, parameters=None):  # noqa: ANN001
        self.statements.append((str(statement), dict(parameters or {})))
        return None

    async def scalar(self, statement, parameters=None):  # noqa: ANN001
        self.statements.append((str(statement), dict(parameters or {})))
        return 0


def _event(created_at: datetime, key: str) -> SettledUsageEvent:
    subject = BudgetSubject(provider="default", subjectType="tenant", subjectId="acme")
    context = BudgetContext(provider="default", primarySubject=subject, attributionSubject=subject)
    return SettledUsageEvent(
        event_id=uuid.uuid4(),
        usage_event_key=key,
        created_at=created_at,
        subject_key="subject",
        attribution_subject_key="subject",
        budget_context_snapshot=context.model_dump(mode="json", by_alias=True),
        provider="openai",
        served_model_name="gpt-test",
        operation_name="chat",
        service_tier=None,
        agent_id=None,
        total_cost_usd=Decimal("1"),
        input_tokens=1,
        output_tokens=1,
        cached_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
    )


@pytest.mark.asyncio
async def test_rollups_cover_every_month_in_the_batch_before_writing() -> None:
    """A backfill batch replays historical usage days that 0195 never seeded."""

    session = _RecordingSession()
    await apply_usage_rollups_in_session(
        session,
        events=(
            _event(datetime(2026, 4, 27, 8, 0, tzinfo=timezone.utc), "old"),
            _event(datetime(2026, 7, 6, 8, 0, tzinfo=timezone.utc), "newer"),
            _event(datetime(2026, 4, 2, 8, 0, tzinfo=timezone.utc), "same-month"),
        ),
    )

    assert session.statements, "the writer issued no statements"
    first_statement, first_parameters = session.statements[0]
    assert "ensure_budget_period_partitions" in first_statement
    assert first_parameters["months"] == [date(2026, 4, 1), date(2026, 7, 1)]
    # Every write must follow the coverage call, not race it.
    assert all("ensure_budget_period_partitions" not in statement for statement, _ in session.statements[1:])


@pytest.mark.asyncio
async def test_rollups_stay_a_no_op_for_an_empty_batch() -> None:
    session = _RecordingSession()
    assert await apply_usage_rollups_in_session(session, events=()) == 0
    assert session.statements == []
