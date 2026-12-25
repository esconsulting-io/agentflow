from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.database import clock as database_clock
from agentflow_core.database.base import ConversationMarkerData
from agentflow_core.goals.conversation_markers import goal_attention_marker_id
from agentflow_core.goals.errors import GoalVersionConflictError
from agentflow_core.goals.models import GoalRunData, GoalSnapshot
from agentflow_core.workers import goal_continuation_reconciliation as reconciliation

REMINDER_AFTER_SECONDS = 2 * 24 * 60 * 60


def _now() -> datetime:
    return datetime(2026, 7, 4, 12, 0, 0, tzinfo=timezone.utc)


def _snapshot(
    *,
    goal_id: str = "goal_1",
    version: int = 3,
    status_message: str = "Review the draft.",
    reminder_state: dict[str, Any] | None = None,
) -> GoalSnapshot:
    extra_metadata: dict[str, Any] = {
        "waiting_on_artifact": {
            "artifact_id": "art_1",
            "goal_version": version,
        }
    }
    if reminder_state is not None:
        extra_metadata["attention_reminders"] = reminder_state
    return GoalSnapshot(
        goal=GoalRunData(
            id=goal_id,
            conversation_id="conv_1",
            objective="Send the reviewed draft",
            status="waiting",
            version=version,
            current_status_message=status_message,
            extra_metadata=extra_metadata,
            created_at=_now() - timedelta(days=5),
            updated_at=_now(),
        )
    )


def _marker(
    *, created_at: datetime, updated_at: datetime | None = None, goal_id: str = "goal_1"
) -> ConversationMarkerData:
    return ConversationMarkerData(
        id="cm_goal_1",
        conversation_id="conv_1",
        kind="needs_review",
        source_type="goal",
        source_id=goal_id,
        value={"status_message": "Review the draft."},
        created_at=created_at,
        updated_at=updated_at or created_at,
    )


async def _reconcile() -> reconciliation.GoalContinuationReconciliationResult:
    return await reconciliation.reconcile_stale_goal_continuations(
        attention_reminder_after_seconds=REMINDER_AFTER_SECONDS,
        attention_nudge_after_seconds=0,
        stale_after_seconds=0,
        limit=10,
    )


@pytest.fixture
def isolated_reconciler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(database_clock, "now_naive", AsyncMock(return_value=_now().replace(tzinfo=None)))
    monkeypatch.setattr(database_clock, "utc_now", AsyncMock(return_value=_now()))
    monkeypatch.setattr(reconciliation, "list_stale_active_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(reconciliation, "list_overdue_goal_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        reconciliation,
        "list_waiting_goals_without_active_continuations",
        AsyncMock(return_value=[]),
    )


async def test_artifact_attention_records_one_system_checkpoint_then_honors_cadence(
    isolated_reconciler: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    episode_started_at = _now() - timedelta(days=3)
    snapshot = _snapshot()
    marker = _marker(created_at=episode_started_at)
    record_checkpoint = AsyncMock()
    wake_goal = AsyncMock()
    monkeypatch.setattr(reconciliation, "list_attention_reminder_goal_ids", AsyncMock(return_value=["goal_1"]))
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(reconciliation.ConversationService, "get_marker", AsyncMock(return_value=marker))
    monkeypatch.setattr(reconciliation.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(reconciliation, "wake_goal", wake_goal)

    result = await _reconcile()

    assert result.scanned == 1
    record_checkpoint.assert_awaited_once()
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.expected_version == 3
    assert checkpoint.outcome == "ask_user"
    assert checkpoint.actor_type == "system"
    assert checkpoint.actor_id == "attention_reminder"
    assert checkpoint.attention_marker_kind == "needs_review"
    assert checkpoint.status_message == "Still waiting on you (3 days): Review the draft."
    assert checkpoint.metadata == {
        "attention_reminders": {
            "count": 1,
            "last_sent_at": _now().isoformat(),
            "original_status_message": "Review the draft.",
        }
    }
    assert record_checkpoint.await_args.args[0] == "goal_1"
    assert record_checkpoint.await_args.kwargs == {
        "expected_attention_episode_started_at": episode_started_at,
    }
    wake_goal.assert_not_awaited()

    inside_cadence = _snapshot(
        version=4,
        status_message=checkpoint.status_message,
        reminder_state=checkpoint.metadata["attention_reminders"],
    )
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=inside_cadence))
    record_checkpoint.reset_mock()

    await _reconcile()

    record_checkpoint.assert_not_awaited()


async def test_stale_reminder_candidate_does_not_abort_later_candidates(
    isolated_reconciler: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    episode_started_at = _now() - timedelta(days=3)
    markers = {
        goal_attention_marker_id(goal_id): _marker(created_at=episode_started_at, goal_id=goal_id)
        for goal_id in ("goal_stale", "goal_fresh")
    }
    record_checkpoint = AsyncMock(side_effect=[GoalVersionConflictError("goal_stale", 2, 3), None])
    monkeypatch.setattr(
        reconciliation,
        "list_attention_reminder_goal_ids",
        AsyncMock(return_value=["goal_stale", "goal_fresh"]),
    )
    monkeypatch.setattr(
        reconciliation.GoalService, "get_goal", AsyncMock(side_effect=lambda goal_id: _snapshot(goal_id=goal_id))
    )
    monkeypatch.setattr(reconciliation.ConversationService, "get_marker", AsyncMock(side_effect=markers.get))
    monkeypatch.setattr(reconciliation.GoalService, "record_checkpoint", record_checkpoint)

    result = await _reconcile()

    assert result.scanned == 2
    assert [call.args[0] for call in record_checkpoint.await_args_list] == [
        "goal_stale",
        "goal_fresh",
    ]


async def test_second_reminder_uses_episode_age_and_original_message(
    isolated_reconciler: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    episode_started_at = _now() - timedelta(days=5)
    first_sent_at = _now() - timedelta(days=2)
    snapshot = _snapshot(
        version=4,
        status_message="Still waiting on you (3 days): Review the draft.",
        reminder_state={
            "count": 1,
            "last_sent_at": first_sent_at.isoformat(),
            "original_status_message": "Review the draft.",
        },
    )
    record_checkpoint = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(reconciliation, "list_attention_reminder_goal_ids", AsyncMock(return_value=["goal_1"]))
    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(
        reconciliation.ConversationService,
        "get_marker",
        AsyncMock(return_value=_marker(created_at=episode_started_at, updated_at=first_sent_at)),
    )
    monkeypatch.setattr(reconciliation.GoalService, "record_checkpoint", record_checkpoint)

    await _reconcile()

    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.status_message == "Still waiting on you (5 days): Review the draft."
    assert "Still waiting on you (3 days)" not in checkpoint.status_message
    assert checkpoint.metadata["attention_reminders"]["count"] == 2
    assert checkpoint.metadata["attention_reminders"]["original_status_message"] == "Review the draft."


async def test_reminder_cap_and_fresh_attention_do_not_checkpoint(
    isolated_reconciler: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_reminders = AsyncMock(return_value=["goal_1"])
    record_checkpoint = AsyncMock()
    monkeypatch.setattr(reconciliation, "list_attention_reminder_goal_ids", list_reminders)
    monkeypatch.setattr(reconciliation.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(
        reconciliation.ConversationService,
        "get_marker",
        AsyncMock(return_value=_marker(created_at=_now() - timedelta(days=10))),
    )
    monkeypatch.setattr(
        reconciliation.GoalService,
        "get_goal",
        AsyncMock(
            return_value=_snapshot(
                version=6,
                reminder_state={
                    "count": 3,
                    "last_sent_at": (_now() - timedelta(days=3)).isoformat(),
                    "original_status_message": "Review the draft.",
                },
            )
        ),
    )

    await _reconcile()
    record_checkpoint.assert_not_awaited()

    monkeypatch.setattr(reconciliation.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(
        reconciliation.ConversationService,
        "get_marker",
        AsyncMock(return_value=_marker(created_at=_now() - timedelta(hours=47))),
    )

    await _reconcile()
    record_checkpoint.assert_not_awaited()
