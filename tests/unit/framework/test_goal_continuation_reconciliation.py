from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.goals.models import GoalContinuationData, GoalRunData, GoalSnapshot
from framework.services import goal_continuation_reconciliation as reconciliation

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 7, 1, 12, 0, 0)


def _continuation() -> GoalContinuationData:
    return GoalContinuationData(
        id="gcont_1",
        goal_id="goal_1",
        conversation_id="conv_1",
        goal_version=3,
        status="active",
        summary="Waiting for a client reply",
        workflow_id="journey_1",
        workflow_run_id="run_1",
        expected_event={"waitType": "event"},
        created_at=_now(),
        updated_at=_now(),
    )


def _snapshot(status: str = "waiting", version: int = 3) -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Finish the rollout",
            status=status,
            version=version,
            created_at=_now(),
            updated_at=_now(),
        )
    )


async def test_reconcile_stale_goal_continuations_closes_wait_and_blocks_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    record_calls: list[tuple[str, Any]] = []

    monkeypatch.setattr(
        reconciliation,
        "_list_stale_active_continuations",
        AsyncMock(return_value=[continuation]),
    )
    close_continuation = AsyncMock(return_value=continuation.model_copy(update={"status": "failed"}))
    get_goal = AsyncMock(return_value=_snapshot())

    async def _record_checkpoint(goal_id: str, checkpoint: Any) -> GoalSnapshot:
        record_calls.append((goal_id, checkpoint))
        return _snapshot(status="blocked", version=4)

    monkeypatch.setattr(reconciliation.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", get_goal)
    monkeypatch.setattr(reconciliation.GoalService, "record_checkpoint", _record_checkpoint)

    result = await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)

    assert result.scanned == 1
    assert result.closed == 1
    assert result.checkpointed == 1
    close_continuation.assert_awaited_once_with("gcont_1", status="failed")
    get_goal.assert_awaited_once_with("goal_1")
    goal_id, checkpoint = record_calls[0]
    assert goal_id == "goal_1"
    assert checkpoint.expected_version == 3
    assert checkpoint.outcome == "block"
    assert checkpoint.actor_id == "goal_continuation_reconciler"
    assert checkpoint.idempotency_key == "goal_continuation_stale:gcont_1:3"
    assert checkpoint.metadata["continuation_id"] == "gcont_1"


async def test_reconcile_stale_goal_continuations_skips_checkpoint_for_already_blocked_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    monkeypatch.setattr(
        reconciliation,
        "_list_stale_active_continuations",
        AsyncMock(return_value=[continuation]),
    )
    monkeypatch.setattr(
        reconciliation.GoalService,
        "close_continuation",
        AsyncMock(return_value=continuation.model_copy(update={"status": "failed"})),
    )
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=_snapshot(status="blocked")))
    record_checkpoint = AsyncMock()
    monkeypatch.setattr(reconciliation.GoalService, "record_checkpoint", record_checkpoint)

    result = await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)

    assert result == reconciliation.GoalContinuationReconciliationResult(scanned=1, closed=1, checkpointed=0)
    record_checkpoint.assert_not_awaited()
