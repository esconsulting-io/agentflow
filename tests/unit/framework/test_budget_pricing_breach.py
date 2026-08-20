"""Unit proof for exceptional provider-attempt settlement hard stops."""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

from framework.budget import attempts
from framework.budget.escrow import BudgetRedisUnavailable
from framework.budget.identity import TenantShardIdentity

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


class _Session:
    commit = AsyncMock()


@asynccontextmanager
async def _session_factory():
    yield _Session()


def _manager() -> attempts.ProviderAttemptBudgetManager:
    return attempts.ProviderAttemptBudgetManager(
        session_factory=_session_factory,
        shard=TenantShardIdentity.from_tenant_database(
            environment="test",
            tenant_database="tenant_one",
        ),
        redis_client=SimpleNamespace(),
    )


def _attempt(*, reservation: str = "1") -> SimpleNamespace:
    counter = SimpleNamespace(spec=SimpleNamespace(counter_key="a" * 64, reservation_usd=Decimal(reservation)))
    return SimpleNamespace(
        plan=SimpleNamespace(
            operation_id=uuid.uuid4(),
            counters=(counter,),
            redis_counters=(SimpleNamespace(),),
        ),
        namespace=SimpleNamespace(),
    )


async def test_provider_boundary_persists_recovery_snapshot_atomically(monkeypatch) -> None:
    manager = _manager()
    admitted = _attempt()
    mark_started = AsyncMock(return_value=True)
    monkeypatch.setattr(manager._provider_boundary_batcher, "mark_started", mark_started)

    await manager.mark_provider_started(admitted)

    mark_started.assert_awaited_once_with(admitted)


async def test_actual_over_reserve_blocks_redis_generation_before_reconciliation(monkeypatch) -> None:
    manager = _manager()
    admitted = _attempt()
    sequence: list[str] = []
    block = AsyncMock(side_effect=lambda **_kwargs: sequence.append("block"))
    reconcile = AsyncMock(side_effect=lambda **_kwargs: sequence.append("reconcile"))
    monkeypatch.setattr(attempts, "_usage_event_for_attempt", lambda *_args: SimpleNamespace(total_cost_usd="2"))
    monkeypatch.setattr(
        manager._settlement_batcher,
        "write",
        AsyncMock(
            return_value=attempts.BudgetSettlementWriteOutcome(
                usage_inserted=True,
                operation_settled=True,
                pricing_breach=True,
            )
        ),
    )
    acknowledge = AsyncMock(return_value=True)
    monkeypatch.setattr(manager._reconciliation_batcher, "acknowledge", acknowledge)
    monkeypatch.setattr(manager._escrow, "block_counters", block)
    monkeypatch.setattr(manager._escrow, "reconcile", reconcile)
    recovery = AsyncMock()
    monkeypatch.setattr(attempts, "begin_budget_redis_recovery_in_session", recovery)

    outcome = await manager.settle(admitted, usage_event=SimpleNamespace())

    assert outcome.redis_reconciled
    block.assert_awaited_once()
    reconcile.assert_awaited_once()
    acknowledge.assert_awaited_once_with(admitted.plan)
    recovery.assert_not_awaited()
    assert sequence == ["block", "reconcile"]


async def test_failed_pricing_breach_hard_stop_fences_the_tenant_redis_epoch(monkeypatch) -> None:
    manager = _manager()
    admitted = _attempt()
    monkeypatch.setattr(attempts, "_usage_event_for_attempt", lambda *_args: SimpleNamespace(total_cost_usd="2"))
    monkeypatch.setattr(
        manager._settlement_batcher,
        "write",
        AsyncMock(
            return_value=attempts.BudgetSettlementWriteOutcome(
                usage_inserted=True,
                operation_settled=True,
                pricing_breach=True,
            )
        ),
    )
    monkeypatch.setattr(
        manager._escrow,
        "block_counters",
        AsyncMock(side_effect=BudgetRedisUnavailable("redis unavailable")),
    )
    reconcile = AsyncMock()
    monkeypatch.setattr(manager._escrow, "reconcile", reconcile)
    recovery = AsyncMock(return_value=2)
    monkeypatch.setattr(attempts, "begin_budget_redis_recovery_in_session", recovery)

    outcome = await manager.settle(admitted, usage_event=SimpleNamespace())

    assert not outcome.redis_reconciled
    recovery.assert_awaited_once()
    reconcile.assert_not_awaited()
