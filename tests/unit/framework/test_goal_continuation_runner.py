from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from framework.goals.models import GoalRunData, GoalSnapshot
from framework.prompts.runtime_block_names import ACTIVE_GOAL_RUNTIME_BLOCK_NAME, GOAL_MODE_PROMPT_BLOCK_NAME
from framework.services.agent_follow_up_service import AgentFollowUpResult
from framework.services.goal_continuation_runner import (
    GoalContinuationFollowUpError,
    goal_continuation_follow_up_part_id,
    run_goal_continuation_follow_up,
)
from framework.services.goal_service import GoalContinuationRequestRecord

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 18, 12, 0, 0)


def _snapshot(status: str = "waiting") -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book the meeting",
            status=status,
            version=2,
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _callback_record(
    event_type: str = "continuation_requested",
    status: str = "waiting",
    continuation_status: str = "active",
) -> GoalContinuationRequestRecord:
    return GoalContinuationRequestRecord(
        snapshot=_snapshot(status=status),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type=event_type,
        summary="Reply webhook received",
        source_event_id="reply_1",
        actor_id="workflow_run_1",
        metadata={"message_id": "msg_1"},
        continuation_status=continuation_status,
    )


async def test_run_goal_continuation_follow_up_runs_root_agent_and_checkpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_continuation_follow_up_part_id(record),
            skipped=False,
            root_call_id="root_1",
        )
    )
    checkpoint_snapshot = _snapshot(status="completed")
    checkpoint = AsyncMock(return_value=checkpoint_snapshot)
    complete_continuation = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)

    result = await run_goal_continuation_follow_up(record)

    trigger_follow_up.assert_awaited_once()
    follow_up_kwargs = trigger_follow_up.await_args.kwargs
    assert follow_up_kwargs["conversation_id"] == "conv_1"
    assert follow_up_kwargs["seed_part_id"] == goal_continuation_follow_up_part_id(record)
    assert follow_up_kwargs["trigger_type"] == "goal_continuation_request"
    assert follow_up_kwargs["trigger_display"] == "External update received"
    assert follow_up_kwargs["call_id_prefix"] == "goal_continuation"
    assert follow_up_kwargs["run_on_duplicate_seed"] is True
    assert follow_up_kwargs["extra_metadata"] == {
        "goal_id": "goal_1",
        "continuation_id": "gcont_1",
        "source_event_id": "reply_1",
    }
    assert "Reply webhook received" in follow_up_kwargs["prompt"]
    assert "msg_1" in follow_up_kwargs["prompt"]

    run_kwargs = follow_up_kwargs["run_kwargs"]
    assert run_kwargs["enable_planning"] is False
    assert run_kwargs["enable_reflection"] is False
    assert "selected_tools" not in run_kwargs
    request_context = run_kwargs["request_context"]
    assert request_context.goal_mode_active is True
    assert ACTIVE_GOAL_RUNTIME_BLOCK_NAME in request_context.runtime_prompt_blocks
    assert "Book the meeting" in request_context.runtime_prompt_blocks[ACTIVE_GOAL_RUNTIME_BLOCK_NAME]
    assert any(
        block.startswith(f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>") for block in request_context.user_prompt_reminder_blocks
    )

    checkpoint.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
    )
    complete_continuation.assert_awaited_once_with("gcont_1")
    assert result is checkpoint_snapshot


async def test_run_goal_continuation_follow_up_allows_non_terminal_next_iteration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_continuation_follow_up_part_id(record),
            skipped=False,
            root_call_id="root_1",
        )
    )
    checkpoint_snapshot = _snapshot(status="waiting")
    checkpoint = AsyncMock(return_value=checkpoint_snapshot)
    complete_continuation = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)

    result = await run_goal_continuation_follow_up(record)

    checkpoint.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
    )
    complete_continuation.assert_awaited_once_with("gcont_1")
    assert result is checkpoint_snapshot
    assert result.goal.status == "waiting"


async def test_run_goal_continuation_follow_up_continues_in_progress_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_continuation_follow_up_part_id(record),
            skipped=False,
            root_call_id="root_1",
        )
    )
    checkpoint_snapshot = _snapshot(status="in_progress")
    progress_snapshot = _snapshot(status="completed")
    checkpoint = AsyncMock(return_value=checkpoint_snapshot)
    complete_continuation = AsyncMock()
    run_progress = AsyncMock(return_value=progress_snapshot)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner, "run_goal_progress_follow_up", run_progress)

    result = await run_goal_continuation_follow_up(record)

    complete_continuation.assert_awaited_once_with("gcont_1")
    run_progress.assert_awaited_once_with(checkpoint_snapshot)
    assert result is progress_snapshot


async def test_run_goal_continuation_follow_up_noops_for_ignored_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    trigger_follow_up = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)

    result = await run_goal_continuation_follow_up(_callback_record(event_type="continuation_ignored"))

    trigger_follow_up.assert_not_awaited()
    assert result is None


async def test_run_goal_continuation_follow_up_allows_duplicate_seed_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_continuation_follow_up_part_id(record),
            skipped=True,
            root_call_id=None,
        )
    )
    checkpoint = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run", checkpoint)

    result = await run_goal_continuation_follow_up(record)

    trigger_follow_up.assert_awaited_once()
    assert trigger_follow_up.await_args.kwargs["run_on_duplicate_seed"] is True
    checkpoint.assert_not_awaited()
    assert result is None


async def test_run_goal_continuation_follow_up_noops_for_terminal_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_continuation_runner

    trigger_follow_up = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)

    result = await run_goal_continuation_follow_up(_callback_record(status="completed"))

    trigger_follow_up.assert_not_awaited()
    assert result is None


async def test_run_goal_continuation_follow_up_blocks_goal_for_failed_follow_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id="msg_seed",
            skipped=False,
            error={"message": "boom"},
            root_call_id="root_1",
        )
    )
    checkpoint = AsyncMock()
    failure_snapshot = _snapshot(status="blocked")
    record_checkpoint = AsyncMock(return_value=failure_snapshot)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "record_checkpoint", record_checkpoint)

    result = await run_goal_continuation_follow_up(record)

    checkpoint.assert_not_awaited()
    record_checkpoint.assert_awaited_once()
    assert result is failure_snapshot
    goal_id, failure_checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert failure_checkpoint.expected_version == 2
    assert failure_checkpoint.outcome == "block"
    assert failure_checkpoint.actor_type == "system"
    assert failure_checkpoint.actor_id == "goal_continuation_runner"
    assert failure_checkpoint.source_event_id == "reply_1"
    assert failure_checkpoint.idempotency_key.startswith("goal_continuation_failure:")
    assert failure_checkpoint.metadata["continuation_id"] == "gcont_1"
    assert failure_checkpoint.metadata["error"] == {"message": "boom"}


async def test_run_goal_continuation_follow_up_returns_blocked_goal_when_trigger_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(side_effect=RuntimeError("runner exploded"))
    failure_snapshot = _snapshot(status="blocked")
    record_checkpoint = AsyncMock(return_value=failure_snapshot)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "record_checkpoint", record_checkpoint)

    result = await run_goal_continuation_follow_up(record)

    record_checkpoint.assert_awaited_once()
    assert result is failure_snapshot
    goal_id, failure_checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert failure_checkpoint.outcome == "block"
    assert failure_checkpoint.metadata["error"] == {
        "error_type": "RuntimeError",
        "error_message": "runner exploded",
    }


async def test_run_goal_continuation_follow_up_blocks_goal_without_root_call_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id="msg_seed",
            skipped=False,
            root_call_id=None,
        )
    )
    checkpoint = AsyncMock()
    failure_snapshot = _snapshot(status="blocked")
    record_checkpoint = AsyncMock(return_value=failure_snapshot)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "record_checkpoint", record_checkpoint)

    result = await run_goal_continuation_follow_up(record)

    checkpoint.assert_not_awaited()
    record_checkpoint.assert_awaited_once()
    assert result is failure_snapshot
    goal_id, failure_checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert failure_checkpoint.outcome == "block"
    assert failure_checkpoint.metadata["error"] == {
        "error_type": "MissingRootCallId",
        "error_message": "Goal continuation follow-up did not produce a root call id.",
    }


async def test_run_goal_continuation_follow_up_blocks_goal_without_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id="msg_seed",
            skipped=False,
            root_call_id="root_1",
        )
    )
    checkpoint = AsyncMock(return_value=None)
    complete_continuation = AsyncMock()
    failure_snapshot = _snapshot(status="blocked")
    record_checkpoint = AsyncMock(return_value=failure_snapshot)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "record_checkpoint", record_checkpoint)

    result = await run_goal_continuation_follow_up(record)

    complete_continuation.assert_not_awaited()
    record_checkpoint.assert_awaited_once()
    assert result is failure_snapshot
    goal_id, failure_checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert failure_checkpoint.outcome == "block"
    assert failure_checkpoint.metadata["error"] == {
        "error_type": "MissingGoalCheckpoint",
        "error_message": "Goal continuation follow-up did not checkpoint the goal.",
    }


async def test_run_goal_continuation_follow_up_raises_when_failure_state_cannot_be_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(side_effect=RuntimeError("runner exploded"))
    record_checkpoint = AsyncMock(side_effect=RuntimeError("db unavailable"))
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "record_checkpoint", record_checkpoint)

    with pytest.raises(GoalContinuationFollowUpError, match="follow-up run failed"):
        await run_goal_continuation_follow_up(record)

    record_checkpoint.assert_awaited_once()
