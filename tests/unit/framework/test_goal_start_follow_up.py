from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from framework.goals.models import GoalCriterionData, GoalRunData, GoalSnapshot
from framework.prompts.runtime_block_names import ACTIVE_GOAL_RUNTIME_BLOCK_NAME, GOAL_MODE_PROMPT_BLOCK_NAME
from framework.services.agent_follow_up_service import AgentFollowUpResult
from framework.services.goal_start_follow_up import (
    create_goal_start_follow_up_run,
    goal_start_follow_up_call_id,
    goal_start_follow_up_part_id,
    goal_start_follow_up_prompt,
    run_goal_start_follow_up,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 21, 12, 0, 0)


def _snapshot() -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book the meeting",
            status="in_progress",
            version=1,
            created_at=_now(),
            updated_at=_now(),
        ),
        criteria=[
            GoalCriterionData(
                id="gcrit_2",
                goal_id="goal_1",
                title="Send an invite",
                status="pending",
                ordinal=1,
                created_at=_now(),
                updated_at=_now(),
            ),
            GoalCriterionData(
                id="gcrit_1",
                goal_id="goal_1",
                title="Find a good time",
                status="pending",
                ordinal=0,
                created_at=_now(),
                updated_at=_now(),
            ),
        ],
    )


async def test_run_goal_start_follow_up_runs_root_agent_and_checkpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_start_follow_up

    snapshot = _snapshot()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_start_follow_up_part_id("goal_1"),
            skipped=False,
            root_call_id="root_1",
        )
    )
    checkpoint_snapshot = _snapshot()
    checkpoint = AsyncMock(return_value=checkpoint_snapshot)
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_start_follow_up, "checkpoint_active_goal_after_completed_run", checkpoint)

    result = await run_goal_start_follow_up(snapshot)

    trigger_follow_up.assert_awaited_once()
    follow_up_kwargs = trigger_follow_up.await_args.kwargs
    assert follow_up_kwargs["conversation_id"] == "conv_1"
    assert follow_up_kwargs["seed_part_id"] == goal_start_follow_up_part_id("goal_1")
    assert follow_up_kwargs["trigger_type"] == "goal_started"
    assert follow_up_kwargs["trigger_display"] == "Goal started"
    assert follow_up_kwargs["call_id_prefix"] == "goal_start"
    assert follow_up_kwargs["root_call_id"] == goal_start_follow_up_call_id("goal_1")
    assert follow_up_kwargs["run_on_duplicate_seed"] is True
    assert follow_up_kwargs["extra_metadata"] == {"goal_id": "goal_1"}
    assert "Book the meeting" in follow_up_kwargs["prompt"]
    assert "Find a good time" in follow_up_kwargs["prompt"]
    assert "Send an invite" in follow_up_kwargs["prompt"]

    run_kwargs = follow_up_kwargs["run_kwargs"]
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
        expected_goal_version=1,
    )
    assert result is checkpoint_snapshot


async def test_create_goal_start_follow_up_run_creates_active_conversation_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_start_follow_up

    snapshot = _snapshot()
    run = type(
        "Run",
        (),
        {
            "id": "run_1",
            "root_call_id": goal_start_follow_up_call_id("goal_1"),
        },
    )()
    get_by_root = AsyncMock(return_value=None)
    start_run = AsyncMock(return_value="run_1")
    get_run = AsyncMock(return_value=run)
    monkeypatch.setattr(goal_start_follow_up.ConversationService, "get_run_by_root_call_id", get_by_root)
    monkeypatch.setattr(goal_start_follow_up, "start_conversation_run", start_run)
    monkeypatch.setattr(goal_start_follow_up.ConversationService, "get_run", get_run)

    result = await create_goal_start_follow_up_run(
        snapshot=snapshot,
        user_id="auth0|user_test",
        agent_id="agent_1",
    )

    assert result is run
    get_by_root.assert_awaited_once_with(goal_start_follow_up_call_id("goal_1"))
    start_run.assert_awaited_once_with(
        conversation_id="conv_1",
        message_id=goal_start_follow_up_part_id("goal_1"),
        root_call_id=goal_start_follow_up_call_id("goal_1"),
        user_id="auth0|user_test",
        agent_id="agent_1",
        stream=False,
        origin_type="goal_started",
    )
    get_run.assert_awaited_once_with("run_1")


async def test_run_goal_start_follow_up_noops_when_seed_already_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_start_follow_up

    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_start_follow_up_part_id("goal_1"),
            skipped=True,
        )
    )
    checkpoint = AsyncMock()
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_start_follow_up, "checkpoint_active_goal_after_completed_run", checkpoint)

    result = await run_goal_start_follow_up(_snapshot())

    assert result is None
    checkpoint.assert_not_awaited()


async def test_run_goal_start_follow_up_blocks_goal_when_agent_run_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_start_follow_up

    snapshot = _snapshot()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_start_follow_up_part_id("goal_1"),
            skipped=False,
            error={"error_type": "ModelError", "error_message": "failed"},
            root_call_id="root_1",
        )
    )
    record_checkpoint = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_start_follow_up.GoalService, "record_checkpoint", record_checkpoint)

    result = await run_goal_start_follow_up(snapshot)

    record_checkpoint.assert_awaited_once()
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.outcome == "block"
    assert checkpoint.actor_type == "system"
    assert checkpoint.actor_id == "goal_start_follow_up"
    assert checkpoint.idempotency_key == "goal_start_failure:goal_1"
    assert result is snapshot


async def test_run_goal_start_follow_up_blocks_goal_when_seed_run_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_start_follow_up

    snapshot = _snapshot()
    trigger_follow_up = AsyncMock(side_effect=RuntimeError("follow-up exploded"))
    record_checkpoint = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_start_follow_up.GoalService, "record_checkpoint", record_checkpoint)

    result = await run_goal_start_follow_up(snapshot)

    record_checkpoint.assert_awaited_once()
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.outcome == "block"
    assert checkpoint.metadata["error"]["error_type"] == "RuntimeError"
    assert result is snapshot


def test_goal_start_follow_up_prompt_orders_criteria() -> None:
    prompt = goal_start_follow_up_prompt(_snapshot())

    assert prompt.index("Find a good time") < prompt.index("Send an invite")
    assert "Begin working toward it now" in prompt
