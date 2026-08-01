from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GoalCriterionData, GoalRunData, GoalSnapshot
from framework.goals.turn_context import add_goal_prompt_blocks
from framework.prompts.runtime_block_names import ACTIVE_GOAL_RUNTIME_BLOCK_NAME, GOAL_MODE_PROMPT_BLOCK_NAME
from framework.services.goal_background_run_guard import GoalBackgroundRunInFlightError
from framework.services.goal_checkpoint_controller import GoalCheckpointRunResult
from framework.services.goal_follow_up_context import GoalFollowUpContext
from framework.services.goal_start_follow_up import (
    create_goal_start_follow_up_run,
    goal_start_follow_up_call_id,
    goal_start_follow_up_part_id,
    goal_start_follow_up_prompt,
    run_goal_start_follow_up,
)
from framework.services.root_agent_follow_up_service import AgentFollowUpResult

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _allow_background_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_start_follow_up

    monkeypatch.setattr(
        goal_start_follow_up,
        "enforce_goal_background_turn_budget",
        AsyncMock(return_value=None),
    )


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


def _checkpoint_result(snapshot: GoalSnapshot, outcome: str = "checkpointed") -> GoalCheckpointRunResult:
    return GoalCheckpointRunResult(outcome, snapshot)


def _follow_up_context(snapshot: GoalSnapshot) -> GoalFollowUpContext:
    request_context = RuntimeContext()
    add_goal_prompt_blocks(request_context, snapshot=snapshot)
    return GoalFollowUpContext(
        snapshot=snapshot,
        request_context=request_context,
    )


def _stub_follow_up_context(monkeypatch: pytest.MonkeyPatch, module: object, snapshot: GoalSnapshot) -> None:
    async def _load_goal_follow_up_context(*, conversation_id: str, goal_id: str | None = None) -> GoalFollowUpContext:
        assert conversation_id == snapshot.goal.conversation_id
        assert goal_id == snapshot.goal.id
        return _follow_up_context(snapshot)

    monkeypatch.setattr(module, "load_goal_follow_up_context", _load_goal_follow_up_context)
    monkeypatch.setattr(module, "ensure_goal_background_run_slot", AsyncMock())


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
    checkpoint = AsyncMock(return_value=_checkpoint_result(checkpoint_snapshot))
    progress_snapshot = checkpoint_snapshot.model_copy(
        update={"goal": checkpoint_snapshot.goal.model_copy(update={"status": "completed", "version": 2})}
    )
    enforce_contract = AsyncMock(return_value=progress_snapshot)
    finish_run = AsyncMock()
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_start_follow_up, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_start_follow_up, "enforce_goal_turn_contract", enforce_contract)
    monkeypatch.setattr(goal_start_follow_up, "finish_conversation_run_best_effort", finish_run)
    _stub_follow_up_context(monkeypatch, goal_start_follow_up, snapshot)

    result = await run_goal_start_follow_up(snapshot, conversation_run_id="run_1")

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
    assert follow_up_kwargs["conversation_run_id"] == "run_1"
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
    enforce_contract.assert_awaited_once_with("goal_1", "root_1")
    assert result is progress_snapshot
    finish_run.assert_awaited_once_with(run_id="run_1", status="completed")


async def test_run_goal_start_follow_up_blocks_when_turn_contract_setup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_start_follow_up

    snapshot = _snapshot()
    current = snapshot.model_copy(update={"goal": snapshot.goal.model_copy(update={"version": 2})})
    blocked = current.model_copy(update={"goal": current.goal.model_copy(update={"status": "blocked", "version": 3})})
    monkeypatch.setattr(
        goal_start_follow_up,
        "trigger_agent_follow_up",
        AsyncMock(
            return_value=AgentFollowUpResult(
                seed_part_id=goal_start_follow_up_part_id("goal_1"),
                skipped=False,
                root_call_id="root_1",
            )
        ),
    )
    monkeypatch.setattr(
        goal_start_follow_up,
        "checkpoint_active_goal_after_completed_run_result",
        AsyncMock(return_value=_checkpoint_result(current)),
    )
    monkeypatch.setattr(
        goal_start_follow_up,
        "enforce_goal_turn_contract",
        AsyncMock(side_effect=RuntimeError("recheck enqueue failed")),
    )
    record_checkpoint = AsyncMock(return_value=blocked)
    monkeypatch.setattr(goal_start_follow_up.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_start_follow_up, "finish_conversation_run_best_effort", AsyncMock())
    _stub_follow_up_context(monkeypatch, goal_start_follow_up, snapshot)

    result = await run_goal_start_follow_up(snapshot, conversation_run_id="run_1")

    assert result is blocked
    failure = record_checkpoint.await_args.args[1]
    assert failure.expected_version == 2
    assert failure.outcome == "block"
    assert failure.metadata["error"]["error_type"] == "RuntimeError"


async def test_run_goal_start_follow_up_returns_terminal_checkpoint_without_progress_loop(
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
    terminal_snapshot = snapshot.model_copy(
        update={"goal": snapshot.goal.model_copy(update={"status": "completed", "version": 2})}
    )
    checkpoint = AsyncMock(return_value=_checkpoint_result(terminal_snapshot))
    enforce_contract = AsyncMock(return_value=terminal_snapshot)
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_start_follow_up, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_start_follow_up, "enforce_goal_turn_contract", enforce_contract)
    monkeypatch.setattr(goal_start_follow_up, "finish_conversation_run_best_effort", AsyncMock())
    _stub_follow_up_context(monkeypatch, goal_start_follow_up, snapshot)

    result = await run_goal_start_follow_up(snapshot, conversation_run_id="run_1")

    assert result is terminal_snapshot
    enforce_contract.assert_awaited_once_with("goal_1", "root_1")


async def test_run_goal_start_follow_up_finishes_run_when_context_disappears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_start_follow_up

    finish_run = AsyncMock()
    monkeypatch.setattr(goal_start_follow_up, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(goal_start_follow_up, "load_goal_follow_up_context", AsyncMock(return_value=None))
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", AsyncMock())

    result = await run_goal_start_follow_up(_snapshot(), conversation_run_id="run_1")

    assert result is None
    finish_run.assert_awaited_once_with(run_id="run_1", status="completed")


async def test_run_goal_start_follow_up_propagates_background_run_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_start_follow_up

    snapshot = _snapshot()
    conflict = GoalBackgroundRunInFlightError(
        conversation_id="conv_1",
        active_run=SimpleNamespace(id="run_active", root_call_id="root_active"),
    )
    record_checkpoint = AsyncMock()
    trigger_follow_up = AsyncMock()
    _stub_follow_up_context(monkeypatch, goal_start_follow_up, snapshot)
    monkeypatch.setattr(goal_start_follow_up, "ensure_goal_background_run_slot", AsyncMock(side_effect=conflict))
    monkeypatch.setattr(goal_start_follow_up.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)

    with pytest.raises(GoalBackgroundRunInFlightError):
        await run_goal_start_follow_up(snapshot)

    record_checkpoint.assert_not_awaited()
    trigger_follow_up.assert_not_awaited()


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


async def test_run_goal_start_follow_up_blocks_goal_when_seed_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_start_follow_up

    snapshot = _snapshot()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_start_follow_up_part_id("goal_1"),
            skipped=True,
        )
    )
    record_checkpoint = AsyncMock(return_value=snapshot)
    finish_run = AsyncMock()
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_start_follow_up.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_start_follow_up, "finish_conversation_run_best_effort", finish_run)
    _stub_follow_up_context(monkeypatch, goal_start_follow_up, snapshot)

    result = await run_goal_start_follow_up(snapshot, conversation_run_id="run_1")

    assert result is snapshot
    finish_run.assert_awaited_once_with(run_id="run_1", status="completed")
    record_checkpoint.assert_awaited_once()
    checkpoint_payload = record_checkpoint.await_args.args[1]
    assert checkpoint_payload.outcome == "block"
    assert checkpoint_payload.metadata["error"]["error_type"] == "FollowUpSkipped"


async def test_run_goal_start_follow_up_blocks_goal_without_root_call_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_start_follow_up

    snapshot = _snapshot()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_start_follow_up_part_id("goal_1"),
            skipped=False,
            root_call_id=None,
        )
    )
    record_checkpoint = AsyncMock(return_value=snapshot)
    finish_run = AsyncMock()
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_start_follow_up.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_start_follow_up, "finish_conversation_run_best_effort", finish_run)
    _stub_follow_up_context(monkeypatch, goal_start_follow_up, snapshot)

    result = await run_goal_start_follow_up(snapshot, conversation_run_id="run_1")

    assert result is snapshot
    finish_run.assert_awaited_once()
    assert finish_run.await_args.kwargs["run_id"] == "run_1"
    assert finish_run.await_args.kwargs["status"] == "failed"
    assert finish_run.await_args.kwargs["error_info"]["error_type"] == "MissingRootCallId"
    record_checkpoint.assert_awaited_once()
    checkpoint_payload = record_checkpoint.await_args.args[1]
    assert checkpoint_payload.outcome == "block"
    assert checkpoint_payload.metadata["error"]["error_type"] == "MissingRootCallId"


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
    monkeypatch.setattr(goal_start_follow_up, "finish_conversation_run_best_effort", AsyncMock())
    _stub_follow_up_context(monkeypatch, goal_start_follow_up, snapshot)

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
    monkeypatch.setattr(goal_start_follow_up, "finish_conversation_run_best_effort", AsyncMock())
    _stub_follow_up_context(monkeypatch, goal_start_follow_up, snapshot)

    result = await run_goal_start_follow_up(snapshot)

    record_checkpoint.assert_awaited_once()
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.outcome == "block"
    assert checkpoint.metadata["error"]["error_type"] == "RuntimeError"
    assert result is snapshot


def test_goal_start_follow_up_prompt_orders_criteria() -> None:
    prompt = goal_start_follow_up_prompt(_snapshot())

    assert prompt.index("Find a good time") < prompt.index("Send an invite")
    assert "Take the next useful step if one is timely" in prompt
    assert "end this turn in a declared state" in prompt
    assert "tactful timing" in prompt
    assert "ask for or request that next step" in prompt
    assert "wait for another user message" not in prompt
    assert "update_goal_criteria" not in prompt
    assert "sleep" not in prompt


def test_goal_start_follow_up_prompt_requires_intake_without_criteria() -> None:
    snapshot = _snapshot().model_copy(update={"criteria": []})

    prompt = goal_start_follow_up_prompt(snapshot)

    assert "draft 1-5 concrete success criteria with update_goal_criteria" in prompt.lower()
    assert "confirm with the user only if the objective is genuinely ambiguous" in prompt
