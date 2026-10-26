"""Tests for bounded Redis budget recovery orchestration."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from framework.budget.grant_repository import BudgetRecoveryBatch, BudgetRecoveryProgress
from framework.budget.identity import TenantShardIdentity
from framework.budget.recovery import run_budget_redis_recovery


def _progress(*, state: str, retained: int) -> BudgetRecoveryProgress:
    return BudgetRecoveryProgress(
        redis_epoch=4 if state == "active" else 5,
        recovery_generation=3 if state == "active" else 4,
        state=state,
        stale_recovery_balance_count=0,
        unpublished_balance_count=0,
        stale_grant_count=0,
        pending_event_count=0,
        retained_balance_count=retained,
    )


@pytest.mark.asyncio
async def test_active_epoch_with_late_retained_capacity_starts_recovery() -> None:
    sessions: list[AsyncMock] = []

    @asynccontextmanager
    async def session_factory():
        session = AsyncMock()
        sessions.append(session)
        yield session

    active_retained = _progress(state="active", retained=1)
    recovering_retained = _progress(state="recovering", retained=1)
    recovering_clear = _progress(state="recovering", retained=0)
    active_clear = _progress(state="active", retained=0)

    with (
        patch(
            "framework.budget.recovery.get_budget_recovery_progress_in_session",
            AsyncMock(
                side_effect=[
                    active_retained,
                    recovering_retained,
                    recovering_retained,
                    recovering_clear,
                    active_clear,
                ]
            ),
        ),
        patch(
            "framework.budget.recovery.begin_budget_redis_recovery_in_session",
            AsyncMock(return_value=5),
        ) as begin_recovery,
        patch(
            "framework.budget.recovery.retain_budget_grants_for_recovery_batch_in_session",
            AsyncMock(return_value=BudgetRecoveryBatch(4, 0, 0)),
        ),
        patch(
            "framework.budget.recovery.load_budget_recovery_namespaces_in_session",
            AsyncMock(return_value=()),
        ),
        patch(
            "framework.budget.recovery.fence_stale_budget_grants_batch_in_session",
            AsyncMock(return_value=0),
        ),
        patch(
            "framework.budget.recovery.fold_next_budget_counter_batch_in_session",
            AsyncMock(return_value=0),
        ),
        patch(
            "framework.budget.recovery.reclaim_retained_budget_capacity_batch_in_session",
            AsyncMock(return_value=1),
        ),
        patch(
            "framework.budget.recovery.activate_budget_redis_epoch_in_session",
            AsyncMock(),
        ) as activate,
    ):
        result = await run_budget_redis_recovery(
            session_factory=session_factory,
            redis_client=AsyncMock(),
            shard=TenantShardIdentity.from_tenant_database(
                environment="test",
                tenant_database="tenant_test",
            ),
        )

    begin_recovery.assert_awaited_once()
    activate.assert_awaited_once()
    assert result.activated
    assert result.reclaimed_balances == 1
    assert result.progress == active_clear
    assert any(session.commit.await_count for session in sessions)
