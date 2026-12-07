from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.goals.models import GoalContinuationData, GoalRunData, GoalSnapshot
from framework.services import goal_continuation_reconciliation as reconciliation
from framework.services.goal_wake_types import WakeReason


@pytest.fixture(autouse=True)
def _no_overdue_deadlines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reconciliation, "_list_overdue_goal_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(reconciliation, "_list_attention_reminder_goal_ids", AsyncMock(return_value=[]))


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


def _snapshot(
    status: str = "waiting",
    version: int = 3,
    goal_id: str = "goal_1",
    *,
    deadline_at: datetime | None = None,
) -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id=goal_id,
            conversation_id="conv_1",
            objective="Finish the rollout",
            status=status,
            version=version,
            deadline_at=deadline_at,
            created_at=_now(),
            updated_at=_now(),
        )
    )


async def test_reconcile_stale_goal_continuations_wakes_with_original_wait_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    wake = AsyncMock(return_value=SimpleNamespace(record=SimpleNamespace(event_type="continuation_requested")))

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
    get_goal = AsyncMock(return_value=_snapshot())

    monkeypatch.setattr(reconciliation.GoalService, "get_goal", get_goal)
    monkeypatch.setattr(reconciliation, "wake_goal", wake)

    result = await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)

    assert result.scanned == 1
    assert result.closed == 1
    assert result.reassessed == 1
    assert result.orphaned_waits == 0
    get_goal.assert_awaited_once_with("goal_1")
    wake.assert_awaited_once_with(
        "goal_1",
        reason=WakeReason.WAIT_STALE,
        payload={
            "wait_summary": "Waiting for a client reply",
            "wait_kind": None,
            "expected_event": {"waitType": "event"},
            "expected_fire_at": None,
        },
        continuation_id="gcont_1",
    )


async def test_reconcile_stale_goal_continuations_does_not_preclose_wait(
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
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    close_continuation = AsyncMock()
    monkeypatch.setattr(reconciliation.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(
        reconciliation,
        "wake_goal",
        AsyncMock(return_value=SimpleNamespace(record=SimpleNamespace(event_type="continuation_requested"))),
    )

    await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)

    close_continuation.assert_not_awaited()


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
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=_snapshot(status="blocked")))
    wake = AsyncMock()
    monkeypatch.setattr(reconciliation, "wake_goal", wake)

    result = await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)

    assert result == reconciliation.GoalContinuationReconciliationResult(scanned=1, closed=0, reassessed=0)
    wake.assert_not_awaited()


async def test_reconcile_orphaned_waiting_goal_reassesses_without_active_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wake = AsyncMock(return_value=SimpleNamespace(record=None))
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
    monkeypatch.setattr(reconciliation, "wake_goal", wake)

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
    wake.assert_awaited_once_with(
        "goal_1",
        reason=WakeReason.ORPHANED_WAIT,
        payload={"goal_version": 3, "status_message": None},
        continuation_id=None,
    )


async def test_reconcile_overdue_deadline_reassesses_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wake = AsyncMock(return_value=SimpleNamespace(record=None))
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
    monkeypatch.setattr(
        reconciliation.GoalService,
        "get_goal",
        AsyncMock(return_value=_snapshot(deadline_at=datetime(2026, 7, 1, 11, 0, 0))),
    )
    monkeypatch.setattr(reconciliation, "wake_goal", wake)

    result = await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)

    assert result == reconciliation.GoalContinuationReconciliationResult(
        scanned=1,
        closed=0,
        reassessed=1,
        overdue_deadlines=1,
    )
    wake.assert_awaited_once_with(
        "goal_1",
        reason=WakeReason.DEADLINE_OVERDUE,
        payload={"deadline_at": "2026-07-01T11:00:00"},
        continuation_id=None,
    )


async def test_reconcile_orphaned_goal_skips_non_waiting_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_orphaned = AsyncMock(return_value=["goal_1"])
    wake = AsyncMock()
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
    monkeypatch.setattr(reconciliation, "wake_goal", wake)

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
    wake.assert_not_awaited()


async def test_reconcile_orphaned_waits_continues_after_version_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _get_goal(goal_id: str) -> GoalSnapshot:
        return _snapshot(goal_id=goal_id)

    wake = AsyncMock(
        side_effect=[reconciliation.GoalVersionConflictError("goal_bad", 1, 2), SimpleNamespace(record=None)]
    )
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
    monkeypatch.setattr(reconciliation, "wake_goal", wake)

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
    assert wake.await_count == 2
    assert [call.args[0] for call in wake.await_args_list] == ["goal_bad", "goal_good"]


@pytest.mark.parametrize(
    "error",
    [
        TypeError("bad payload"),
        ValueError("invalid decision"),
        RuntimeError("broken dispatch"),
        ConnectionError("offline"),
    ],
)
async def test_reconciliation_surfaces_failed_wakes_instead_of_reporting_success(monkeypatch, error):
    monkeypatch.setattr(reconciliation, "_list_stale_active_continuations", AsyncMock(return_value=[_continuation()]))
    monkeypatch.setattr(reconciliation, "_list_waiting_goals_without_active_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(reconciliation, "wake_goal", AsyncMock(side_effect=error))

    with pytest.raises(type(error), match=str(error)):
        await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)


async def test_reconciliation_skips_goal_that_disappeared_during_the_sweep(monkeypatch):
    monkeypatch.setattr(reconciliation, "_list_stale_active_continuations", AsyncMock(return_value=[_continuation()]))
    monkeypatch.setattr(reconciliation, "_list_waiting_goals_without_active_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(reconciliation, "wake_goal", AsyncMock(side_effect=reconciliation.GoalNotFoundError("removed")))

    result = await reconciliation.reconcile_stale_goal_continuations(stale_after_seconds=3600, limit=10)

    assert result.scanned == 1
    assert result.reassessed == result.closed == 0
