from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from framework.goals.models import GoalContinuationData, GoalRunData, GoalSnapshot
from framework.services import goal_continuation_reconciliation as reconciliation, goal_progress_follow_up

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _no_overdue_deadlines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reconciliation, "_list_overdue_goal_ids", AsyncMock(return_value=[]))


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


def _snapshot(status: str = "waiting", version: int = 3, goal_id: str = "goal_1") -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id=goal_id,
            conversation_id="conv_1",
            objective="Finish the rollout",
            status=status,
            version=version,
            created_at=_now(),
            updated_at=_now(),
        )
    )


async def test_reconcile_stale_goal_continuations_closes_wait_and_reassesses_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    reassessment = AsyncMock(return_value=_snapshot(version=4))

    monkeypatch.setattr(
        reconciliation,
        "_list_stale_active_continuations",
        AsyncMock(return_value=[continuation]),
    )
    monkeypatch.setattr(
        reconciliation,
        "_list_waiting_goals_without_active_continuations",
        AsyncMock(return_value=[]),
    )
    close_continuation = AsyncMock(return_value=continuation.model_copy(update={"status": "failed"}))
    get_goal = AsyncMock(return_value=_snapshot())

    monkeypatch.setattr(reconciliation.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", get_goal)
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", reassessment)

    result = await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)

    assert result.scanned == 1
    assert result.closed == 1
    assert result.reassessed == 1
    assert result.orphaned_waits == 0
    close_continuation.assert_awaited_once_with("gcont_1", status="failed")
    get_goal.assert_awaited_once_with("goal_1")
    reassessment.assert_awaited_once()
    assert reassessment.await_args.args[0].goal.id == "goal_1"
    assert reassessment.await_args.kwargs == {
        "reason_key": "stale_continuation:gcont_1:3",
        "allow_waiting_start": True,
    }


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
        reconciliation,
        "_list_waiting_goals_without_active_continuations",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        reconciliation.GoalService,
        "close_continuation",
        AsyncMock(return_value=continuation.model_copy(update={"status": "failed"})),
    )
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=_snapshot(status="blocked")))
    reassessment = AsyncMock()
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", reassessment)

    result = await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)

    assert result == reconciliation.GoalContinuationReconciliationResult(scanned=1, closed=1, reassessed=0)
    reassessment.assert_not_awaited()


async def test_reconcile_orphaned_waiting_goal_reassesses_without_active_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reassessment = AsyncMock(return_value=_snapshot(version=4))
    monkeypatch.setattr(
        reconciliation,
        "_list_stale_active_continuations",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        reconciliation,
        "_list_waiting_goals_without_active_continuations",
        AsyncMock(return_value=["goal_1"]),
    )
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", reassessment)

    result = await reconciliation.reconcile_stale_goal_continuations(
        attention_nudge_after_seconds=1800,
        stale_after_seconds=3600,
        limit=10,
    )

    assert result == reconciliation.GoalContinuationReconciliationResult(
        scanned=1,
        closed=0,
        reassessed=1,
        orphaned_waits=1,
    )
    reassessment.assert_awaited_once()
    assert reassessment.await_args.args[0].goal.id == "goal_1"
    assert reassessment.await_args.kwargs == {
        "reason_key": "orphaned_wait:goal_1:3",
        "allow_waiting_start": True,
    }


async def test_reconcile_overdue_deadline_reassesses_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reassessment = AsyncMock(return_value=_snapshot(version=4))
    monkeypatch.setattr(
        reconciliation,
        "_list_stale_active_continuations",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        reconciliation,
        "_list_overdue_goal_ids",
        AsyncMock(return_value=["goal_1"]),
    )
    monkeypatch.setattr(
        reconciliation,
        "_list_waiting_goals_without_active_continuations",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", reassessment)

    result = await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)

    assert result == reconciliation.GoalContinuationReconciliationResult(
        scanned=1,
        closed=0,
        reassessed=1,
        overdue_deadlines=1,
    )
    reassessment.assert_awaited_once()
    assert reassessment.await_args.args[0].goal.id == "goal_1"
    assert reassessment.await_args.kwargs == {
        "reason_key": "overdue_deadline:goal_1:3",
        "allow_waiting_start": True,
    }


async def test_reconcile_orphaned_goal_skips_non_waiting_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_orphaned = AsyncMock(return_value=["goal_1"])
    reassessment = AsyncMock()
    monkeypatch.setattr(
        reconciliation,
        "_list_stale_active_continuations",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        reconciliation,
        "_list_waiting_goals_without_active_continuations",
        list_orphaned,
    )
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=_snapshot(status="in_progress")))
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", reassessment)

    result = await reconciliation.reconcile_stale_goal_continuations(
        attention_nudge_after_seconds=1800,
        stale_after_seconds=3600,
        limit=10,
    )

    assert result == reconciliation.GoalContinuationReconciliationResult(
        scanned=1,
        closed=0,
        reassessed=0,
        orphaned_waits=0,
    )
    list_orphaned.assert_awaited_once_with(attention_nudge_after_seconds=1800, limit=10)
    reassessment.assert_not_awaited()


async def test_reconcile_orphaned_waits_continues_after_reassessment_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _get_goal(goal_id: str) -> GoalSnapshot:
        return _snapshot(goal_id=goal_id)

    reassessment = AsyncMock(side_effect=[ValueError("bad checkpoint decision"), _snapshot(goal_id="goal_good")])
    monkeypatch.setattr(
        reconciliation,
        "_list_stale_active_continuations",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        reconciliation,
        "_list_waiting_goals_without_active_continuations",
        AsyncMock(return_value=["goal_bad", "goal_good"]),
    )
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", _get_goal)
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", reassessment)

    result = await reconciliation.reconcile_stale_goal_continuations(
        attention_nudge_after_seconds=1800,
        stale_after_seconds=3600,
        limit=10,
    )

    assert result == reconciliation.GoalContinuationReconciliationResult(
        scanned=2,
        closed=0,
        reassessed=1,
        orphaned_waits=2,
    )
    assert reassessment.await_count == 2
    assert [call.args[0].goal.id for call in reassessment.await_args_list] == ["goal_bad", "goal_good"]
