from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agentflow_core.agents.goal_background_run_guard import enforce_goal_background_turn_budget
from agentflow_core.agents.goal_continuation_runner import (
    run_goal_wake_follow_up,
)
from agentflow_core.agents.goal_progress_follow_up import run_goal_progress_follow_up
from agentflow_core.agents.goal_start_follow_up import run_goal_start_follow_up
from agentflow_core.database import clock as database_clock
from agentflow_core.database.base import GoalBackgroundTurnCountsData
from agentflow_core.goals.models import GoalRunData, GoalSnapshot
from agentflow_core.goals.service_support import GoalContinuationRequestRecord
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.asyncio]

_NOW = datetime(2026, 7, 26, 12, 0, 0)
_GOAL_ID = RealTestDataFactory.create_unique_id("goal")
_CONVERSATION_ID = RealTestDataFactory.create_unique_id("conv")
_USER_ID = canonical_test_user_id(RealTestDataFactory.create_unique_id("auth0"))


@pytest.fixture(autouse=True)
def _database_clock(monkeypatch):
    monkeypatch.setattr(database_clock, "now_naive", AsyncMock(return_value=_NOW))
    monkeypatch.setattr(database_clock, "utc_now", AsyncMock(return_value=_NOW.replace(tzinfo=timezone.utc)))


def _snapshot(*, status: str = "in_progress", version: int = 4) -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id=_GOAL_ID,
            conversation_id=_CONVERSATION_ID,
            objective="Prepare the renewal recommendation",
            status=status,
            version=version,
            created_by_user_id=_USER_ID,
            created_at=_NOW - timedelta(days=4),
            updated_at=_NOW,
        )
    )


def _waiting_snapshot(snapshot: GoalSnapshot) -> GoalSnapshot:
    return snapshot.model_copy(
        update={
            "goal": snapshot.goal.model_copy(
                update={
                    "status": "waiting",
                    "version": snapshot.goal.version + 1,
                }
            )
        }
    )


def _continuation_record(
    *,
    snapshot: GoalSnapshot | None = None,
    metadata: dict[str, Any] | None = None,
) -> GoalContinuationRequestRecord:
    return GoalContinuationRequestRecord(
        snapshot=snapshot if snapshot is not None else _snapshot(status="waiting"),
        continuation_id=RealTestDataFactory.create_unique_id("gcont"),
        idempotency_key=RealTestDataFactory.create_unique_id("callback"),
        event_type="continuation_requested",
        actor_type="workflow",
        summary="Customer reply received",
        source_event_id=RealTestDataFactory.create_unique_id("evt"),
        actor_id=RealTestDataFactory.create_unique_id("workflow_run"),
        metadata=metadata if metadata is not None else {},
        continuation_status="active",
    )


async def test_turn_below_both_limits_proceeds_without_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentflow_core.agents import goal_background_run_guard
    from agentflow_core.config import settings

    record_checkpoint = AsyncMock()
    monkeypatch.setattr(settings.settings, "GOAL_MAX_BACKGROUND_TURNS_PER_DAY", 2)
    monkeypatch.setattr(settings.settings, "GOAL_MAX_BACKGROUND_TURNS_TOTAL", 4)
    monkeypatch.setattr(
        goal_background_run_guard.ConversationService,
        "count_goal_background_turns",
        AsyncMock(return_value=GoalBackgroundTurnCountsData(daily_count=1, total_count=3)),
    )
    monkeypatch.setattr(goal_background_run_guard.GoalService, "record_checkpoint", record_checkpoint)

    result = await enforce_goal_background_turn_budget(
        _snapshot(),
        root_call_id=RealTestDataFactory.create_unique_id("goal_progress"),
    )

    assert result is None
    record_checkpoint.assert_not_awaited()


async def test_daily_budget_records_needs_reply_waiting_checkpoint_and_uses_rolling_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_background_run_guard
    from agentflow_core.config import settings

    snapshot = _snapshot()
    waiting = _waiting_snapshot(snapshot)
    count_turns = AsyncMock(return_value=GoalBackgroundTurnCountsData(daily_count=2, total_count=3))
    record_checkpoint = AsyncMock(return_value=waiting)
    monkeypatch.setattr(settings.settings, "GOAL_MAX_BACKGROUND_TURNS_PER_DAY", 2)
    monkeypatch.setattr(settings.settings, "GOAL_MAX_BACKGROUND_TURNS_TOTAL", 200)
    monkeypatch.setattr(goal_background_run_guard.ConversationService, "count_goal_background_turns", count_turns)
    monkeypatch.setattr(goal_background_run_guard.GoalService, "record_checkpoint", record_checkpoint)
    log_info = Mock()
    monkeypatch.setattr(goal_background_run_guard.logger, "info", log_info)

    root_call_id = RealTestDataFactory.create_unique_id("goal_progress")
    result = await enforce_goal_background_turn_budget(
        snapshot,
        root_call_id=root_call_id,
    )

    assert result is waiting
    count_turns.assert_awaited_once_with(
        snapshot.goal.conversation_id,
        since=_NOW.replace(tzinfo=timezone.utc) - timedelta(hours=24),
        exclude_root_call_id=root_call_id,
        exclude_seed_part_id=None,
    )
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.outcome == "ask_user"
    assert checkpoint.actor_type == "system"
    assert checkpoint.attention_marker_kind == "needs_reply"
    assert checkpoint.status_message == (
        "This goal hit its automatic work limit (2 background steps today). "
        "Review the timeline and send a message to continue."
    )
    assert waiting.goal.status == "waiting"
    log_info.assert_called_once_with(
        "Goal background-turn budget exhausted",
        event="goal_turn_budget_exhausted",
        data={
            "goal_id": snapshot.goal.id,
            "daily_count": 2,
            "total_count": 3,
        },
    )


async def test_total_budget_records_waiting_checkpoint_before_another_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_background_run_guard
    from agentflow_core.config import settings

    snapshot = _snapshot()
    waiting = _waiting_snapshot(snapshot)
    record_checkpoint = AsyncMock(return_value=waiting)
    monkeypatch.setattr(settings.settings, "GOAL_MAX_BACKGROUND_TURNS_PER_DAY", 20)
    monkeypatch.setattr(settings.settings, "GOAL_MAX_BACKGROUND_TURNS_TOTAL", 3)
    monkeypatch.setattr(
        goal_background_run_guard.ConversationService,
        "count_goal_background_turns",
        AsyncMock(return_value=GoalBackgroundTurnCountsData(daily_count=1, total_count=3)),
    )
    monkeypatch.setattr(
        goal_background_run_guard.GoalService,
        "record_checkpoint",
        record_checkpoint,
    )

    root_call_id = RealTestDataFactory.create_unique_id("goal_progress")
    result = await enforce_goal_background_turn_budget(
        snapshot,
        root_call_id=root_call_id,
    )

    assert result is waiting
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.status_message == (
        "This goal hit its lifetime automatic work limit (3 background steps). "
        "Review the timeline and send a message to continue."
    )
    assert "today" not in checkpoint.status_message


async def test_queued_goal_start_rechecks_budget_before_triggering_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentflow_core.agents import goal_start_follow_up

    snapshot = _snapshot()
    waiting = _waiting_snapshot(snapshot)
    root_call_id = goal_start_follow_up.goal_start_follow_up_call_id(snapshot.goal.id)
    enforce_budget = AsyncMock(return_value=waiting)
    finish_run = AsyncMock()
    trigger_follow_up = AsyncMock()
    conversation_run_id = RealTestDataFactory.create_unique_id("run")
    monkeypatch.setattr(
        goal_start_follow_up,
        "load_goal_follow_up_context",
        AsyncMock(return_value=SimpleNamespace(snapshot=snapshot, request_context=SimpleNamespace())),
    )
    monkeypatch.setattr(goal_start_follow_up, "ensure_goal_background_run_slot", AsyncMock())
    monkeypatch.setattr(goal_start_follow_up, "enforce_goal_background_turn_budget", enforce_budget)
    monkeypatch.setattr(goal_start_follow_up, "settle_conversation_run", finish_run)
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)

    result = await run_goal_start_follow_up(
        snapshot,
        conversation_run_id=conversation_run_id,
        root_call_id=root_call_id,
    )

    assert result is waiting
    enforce_budget.assert_awaited_once_with(
        snapshot,
        root_call_id=root_call_id,
        seed_part_id=goal_start_follow_up.goal_start_follow_up_part_id(snapshot.goal.id),
    )
    finish_run.assert_awaited_once_with(run_id=conversation_run_id, status="cancelled")
    trigger_follow_up.assert_not_awaited()


async def test_goal_progress_budget_breach_stops_before_run_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentflow_core.agents import goal_progress_follow_up

    snapshot = _snapshot()
    waiting = _waiting_snapshot(snapshot)
    enforce_budget = AsyncMock(return_value=waiting)
    find_run = AsyncMock(return_value=None)
    start_run = AsyncMock()
    trigger_follow_up = AsyncMock()
    monkeypatch.setattr(
        goal_progress_follow_up,
        "load_goal_follow_up_context",
        AsyncMock(return_value=SimpleNamespace(snapshot=snapshot, request_context=SimpleNamespace())),
    )
    monkeypatch.setattr(goal_progress_follow_up, "ensure_goal_background_run_slot", AsyncMock())
    monkeypatch.setattr(goal_progress_follow_up, "enforce_goal_background_turn_budget", enforce_budget)
    monkeypatch.setattr(goal_progress_follow_up.ConversationService, "get_run_by_root_call_id", find_run)
    monkeypatch.setattr(goal_progress_follow_up, "start_conversation_run", start_run)
    monkeypatch.setattr(goal_progress_follow_up, "trigger_agent_follow_up", trigger_follow_up)

    result = await run_goal_progress_follow_up(snapshot)

    assert result is waiting
    find_run.assert_not_awaited()
    start_run.assert_not_awaited()
    trigger_follow_up.assert_not_awaited()


async def test_continuation_callback_preserves_payload_and_open_wait_when_budget_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_continuation_runner

    snapshot = _snapshot(status="waiting")
    waiting = _waiting_snapshot(snapshot)
    callback_payload = {
        "wakeResult": {
            "branchId": "reply_received",
            "payload": {"messageId": RealTestDataFactory.create_unique_id("msg")},
        }
    }
    record = _continuation_record(snapshot=snapshot, metadata=callback_payload)
    ensure_slot = AsyncMock()
    enforce_budget = AsyncMock(return_value=waiting)
    complete_continuation = AsyncMock()
    find_run = AsyncMock(return_value=None)
    start_run = AsyncMock()
    trigger_follow_up = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "ensure_goal_background_run_slot", ensure_slot)
    monkeypatch.setattr(goal_continuation_runner, "enforce_goal_background_turn_budget", enforce_budget)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner.ConversationService, "get_run_by_root_call_id", find_run)
    monkeypatch.setattr(goal_continuation_runner, "start_conversation_run", start_run)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)

    result = await run_goal_wake_follow_up(record)

    assert result is waiting
    assert record.metadata == callback_payload
    complete_continuation.assert_not_awaited()
    find_run.assert_not_awaited()
    start_run.assert_not_awaited()
    trigger_follow_up.assert_not_awaited()
