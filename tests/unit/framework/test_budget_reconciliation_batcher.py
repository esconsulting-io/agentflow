from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

from framework.budget import attempts

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


class _Session:
    def __init__(self) -> None:
        self.commit = AsyncMock()


def _plan() -> SimpleNamespace:
    return SimpleNamespace(
        period=SimpleNamespace(period_start=date(2026, 8, 1)),
        operation_id=uuid.uuid4(),
        counters=(SimpleNamespace(), SimpleNamespace()),
    )


async def test_concurrent_redis_acknowledgements_share_one_postgres_batch(monkeypatch) -> None:
    sessions: list[_Session] = []

    @asynccontextmanager
    async def session_factory():
        session = _Session()
        sessions.append(session)
        yield session

    plans = (_plan(), _plan(), _plan())
    mark_many = AsyncMock(return_value=(True, True, True))
    monkeypatch.setattr(
        attempts,
        "mark_budget_operations_redis_reconciled_in_session",
        mark_many,
    )
    batcher = attempts.BudgetRedisReconciliationBatcher(
        session_factory=session_factory,
        flush_delay_seconds=0.001,
    )

    outcomes = await asyncio.gather(*(batcher.acknowledge(plan) for plan in plans))

    assert outcomes == [True, True, True]
    mark_many.assert_awaited_once_with(sessions[0], plans=plans)
    sessions[0].commit.assert_awaited_once()


async def test_failed_acknowledgement_batch_is_conservative_for_every_waiter(monkeypatch) -> None:
    @asynccontextmanager
    async def session_factory():
        yield _Session()

    monkeypatch.setattr(
        attempts,
        "mark_budget_operations_redis_reconciled_in_session",
        AsyncMock(side_effect=RuntimeError("postgres unavailable")),
    )
    batcher = attempts.BudgetRedisReconciliationBatcher(
        session_factory=session_factory,
        flush_delay_seconds=0,
    )

    outcomes = await asyncio.gather(*(batcher.acknowledge(_plan()) for _index in range(2)))

    assert outcomes == [False, False]


async def test_concurrent_provider_boundaries_share_one_postgres_batch(monkeypatch) -> None:
    sessions: list[_Session] = []

    @asynccontextmanager
    async def session_factory():
        session = _Session()
        sessions.append(session)
        yield session

    admitted = tuple(SimpleNamespace(plan=_plan()) for _index in range(3))
    snapshots = {attempt.plan.operation_id: {"operation_id": str(attempt.plan.operation_id)} for attempt in admitted}
    mark_many = AsyncMock(return_value=(True, True, True))
    monkeypatch.setattr(attempts, "insert_budget_operations_provider_ready_in_session", mark_many)
    monkeypatch.setattr(
        attempts,
        "admitted_budget_attempt_snapshot",
        lambda attempt: snapshots[attempt.plan.operation_id],
    )
    batcher = attempts.BudgetProviderBoundaryBatcher(
        session_factory=session_factory,
        flush_delay_seconds=0.001,
        worker_count=1,
    )

    outcomes = await asyncio.gather(*(batcher.mark_started(attempt) for attempt in admitted))

    assert outcomes == [True, True, True]
    mark_many.assert_awaited_once_with(
        sessions[0],
        attempts=tuple((attempt.plan, snapshots[attempt.plan.operation_id]) for attempt in admitted),
    )
    sessions[0].commit.assert_awaited_once()


async def test_provider_boundaries_use_independent_group_commit_lanes(monkeypatch) -> None:
    sessions: list[_Session] = []

    @asynccontextmanager
    async def session_factory():
        session = _Session()
        sessions.append(session)
        yield session

    admitted = tuple(SimpleNamespace(plan=_plan()) for _index in range(8))
    snapshots = {attempt.plan.operation_id: {"operation_id": str(attempt.plan.operation_id)} for attempt in admitted}

    async def mark_many(_session, *, attempts):
        return tuple(True for _attempt in attempts)

    mark_many_mock = AsyncMock(side_effect=mark_many)
    monkeypatch.setattr(attempts, "insert_budget_operations_provider_ready_in_session", mark_many_mock)
    monkeypatch.setattr(
        attempts,
        "admitted_budget_attempt_snapshot",
        lambda attempt: snapshots[attempt.plan.operation_id],
    )
    batcher = attempts.BudgetProviderBoundaryBatcher(
        session_factory=session_factory,
        flush_delay_seconds=0.001,
        worker_count=4,
    )

    outcomes = await asyncio.gather(*(batcher.mark_started(attempt) for attempt in admitted))

    assert outcomes == [True] * 8
    assert mark_many_mock.await_count == 4
    assert len(sessions) == 4
    assert all(session.commit.await_count == 1 for session in sessions)


async def test_concurrent_operation_plans_share_one_postgres_batch(monkeypatch) -> None:
    sessions: list[_Session] = []

    @asynccontextmanager
    async def session_factory():
        session = _Session()
        sessions.append(session)
        yield session

    requests = tuple({"event_key": f"event-{index}"} for index in range(3))
    plans = (_plan(), _plan(), _plan())
    plan_many = AsyncMock(return_value=plans)
    monkeypatch.setattr(attempts, "plan_budget_operations_from_authority_in_session", plan_many)
    batcher = attempts.BudgetOperationPlanningBatcher(
        session_factory=session_factory,
        flush_delay_seconds=0.001,
    )

    outcomes = await asyncio.gather(*(batcher.plan(request) for request in requests))

    assert outcomes == list(plans)
    plan_many.assert_awaited_once_with(sessions[0], requests=requests, write_journal=False)
    sessions[0].commit.assert_not_awaited()


async def test_concurrent_settlements_share_one_postgres_batch(monkeypatch) -> None:
    sessions: list[_Session] = []

    @asynccontextmanager
    async def session_factory():
        session = _Session()
        sessions.append(session)
        yield session

    attempts_to_settle = tuple(SimpleNamespace(plan=_plan()) for _index in range(3))
    usage_events = tuple(SimpleNamespace(usage_event_key=f"event-{index}") for index in range(3))
    expected = tuple(
        attempts.BudgetSettlementWriteOutcome(
            usage_inserted=True,
            operation_settled=True,
            pricing_breach=False,
        )
        for _index in range(3)
    )
    settle_many = AsyncMock(return_value=expected)
    monkeypatch.setattr(attempts, "settle_budget_operations_with_usage_in_session", settle_many)
    batcher = attempts.BudgetSettlementBatcher(
        session_factory=session_factory,
        flush_delay_seconds=0.001,
    )

    outcomes = await asyncio.gather(
        *(
            batcher.write(attempt, usage_event=usage_event)
            for attempt, usage_event in zip(attempts_to_settle, usage_events, strict=True)
        )
    )

    assert outcomes == list(expected)
    settle_many.assert_awaited_once()
    assert settle_many.await_args.args[0] is sessions[0]
    assert settle_many.await_args.kwargs["items"] == tuple(
        (attempt.plan, usage_event) for attempt, usage_event in zip(attempts_to_settle, usage_events, strict=True)
    )
    sessions[0].commit.assert_awaited_once()


async def test_settlement_has_no_separate_cost_input_that_can_disagree_with_usage(monkeypatch) -> None:
    @asynccontextmanager
    async def session_factory():
        yield _Session()

    settle_many = AsyncMock()
    monkeypatch.setattr(attempts, "settle_budget_operations_with_usage_in_session", settle_many)
    batcher = attempts.BudgetSettlementBatcher(
        session_factory=session_factory,
        flush_delay_seconds=0,
    )
    usage_event = SimpleNamespace(usage_event_key="event-1", total_cost_usd=2)

    with pytest.raises(TypeError, match="unexpected keyword argument 'actual_cost_usd'"):
        await batcher.write(
            SimpleNamespace(plan=_plan()),
            usage_event=usage_event,
            actual_cost_usd=1,  # type: ignore[call-arg]
        )

    settle_many.assert_not_awaited()
