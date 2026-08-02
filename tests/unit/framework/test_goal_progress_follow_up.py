from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GoalCriterionData, GoalRunData, GoalSnapshot
from framework.goals.turn_context import add_goal_prompt_blocks
from framework.prompts.runtime_block_names import ACTIVE_GOAL_RUNTIME_BLOCK_NAME, GOAL_MODE_PROMPT_BLOCK_NAME
from framework.services.goal_background_run_guard import GoalBackgroundRunInFlightError
from framework.services.goal_checkpoint_controller import GoalCheckpointRunResult
from framework.services.goal_follow_up_context import GoalFollowUpContext
from framework.services.goal_progress_follow_up import (
    goal_progress_follow_up_call_id,
    goal_progress_follow_up_part_id,
    goal_progress_follow_up_prompt,
    run_goal_progress_follow_up,
)
from framework.services.root_agent_follow_up_service import AgentFollowUpResult

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 22, 12, 0, 0)


def _snapshot(
    status: str = "in_progress",
    version: int = 2,
    *,
    current_summary: str | None = None,
) -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Prepare a goals feature demo",
            status=status,
            version=version,
            created_by_user_id="auth0|user_1",
            current_summary=current_summary,
            created_at=_now(),
            updated_at=_now(),
        ),
        criteria=[
            GoalCriterionData(
                id="gcrit_1",
                goal_id="goal_1",
                title="Provide the final summary",
                status="pending",
                ordinal=0,
                created_at=_now(),
                updated_at=_now(),
            ),
            GoalCriterionData(
                id="gcrit_2",
                goal_id="goal_1",
                title="Draft checklist",
                status="satisfied",
                ordinal=1,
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


def _stub_follow_up_contexts(
    monkeypatch: pytest.MonkeyPatch,
    module: object,
    *snapshots: GoalSnapshot,
) -> AsyncMock:
    load_context = AsyncMock(side_effect=[_follow_up_context(snapshot) for snapshot in snapshots])
    monkeypatch.setattr(module, "load_goal_follow_up_context", load_context)
    monkeypatch.setattr(module, "ensure_goal_background_run_slot", AsyncMock())
    monkeypatch.setattr(module, "enforce_goal_background_turn_budget", AsyncMock(return_value=None))
    return load_context


def test_goal_progress_follow_up_ids_include_optional_reason_key() -> None:
    default_call_id = goal_progress_follow_up_call_id("goal_1", 2)
    first_action_call_id = goal_progress_follow_up_call_id(
        "goal_1",
        2,
        reason_key="artifact_action:ctx_action_art_1_sent",
    )
    second_action_call_id = goal_progress_follow_up_call_id(
        "goal_1",
        2,
        reason_key="artifact_action:ctx_action_art_2_sent",
    )

    assert first_action_call_id != default_call_id
    assert second_action_call_id != first_action_call_id
    assert goal_progress_follow_up_part_id(
        "goal_1",
        2,
        reason_key="artifact_action:ctx_action_art_1_sent",
    ) != goal_progress_follow_up_part_id("goal_1", 2)


async def test_run_goal_progress_follow_up_runs_one_step_and_checkpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_progress_follow_up

    snapshot = _snapshot()
    terminal_snapshot = _snapshot(status="completed", version=3)
    get_run = AsyncMock(return_value=None)
    get_conversation = AsyncMock(return_value=SimpleNamespace(agent_id="agent_1"))
    start_run = AsyncMock(return_value="run_1")
    finish_run = AsyncMock()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_progress_follow_up_part_id("goal_1", 2),
            skipped=False,
            root_call_id=goal_progress_follow_up_call_id("goal_1", 2),
        )
    )
    checkpoint = AsyncMock(return_value=_checkpoint_result(terminal_snapshot))
    monkeypatch.setattr(goal_progress_follow_up.ConversationService, "get_run_by_root_call_id", get_run)
    monkeypatch.setattr(goal_progress_follow_up.ConversationService, "get_conversation", get_conversation)
    monkeypatch.setattr(goal_progress_follow_up, "start_conversation_run", start_run)
    monkeypatch.setattr(goal_progress_follow_up, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(goal_progress_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_progress_follow_up, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    enforce_contract = AsyncMock(return_value=terminal_snapshot)
    monkeypatch.setattr(goal_progress_follow_up, "enforce_goal_turn_contract", enforce_contract)
    _stub_follow_up_contexts(monkeypatch, goal_progress_follow_up, snapshot)

    result = await run_goal_progress_follow_up(snapshot, run_user_id="auth0|editor_1")

    root_call_id = goal_progress_follow_up_call_id("goal_1", 2)
    seed_part_id = goal_progress_follow_up_part_id("goal_1", 2)
    start_run.assert_awaited_once_with(
        conversation_id="conv_1",
        message_id=seed_part_id,
        root_call_id=root_call_id,
        user_id="auth0|editor_1",
        agent_id="agent_1",
        stream=False,
        origin_type="goal_progress",
    )
    trigger_follow_up.assert_awaited_once()
    follow_up_kwargs = trigger_follow_up.await_args.kwargs
    assert follow_up_kwargs["conversation_id"] == "conv_1"
    assert follow_up_kwargs["seed_part_id"] == seed_part_id
    assert follow_up_kwargs["root_call_id"] == root_call_id
    assert follow_up_kwargs["trigger_type"] == "goal_progress"
    assert follow_up_kwargs["extra_metadata"] == {"goal_id": "goal_1", "goal_version": 2}
    assert follow_up_kwargs["run_user_id"] == "auth0|editor_1"
    request_context = follow_up_kwargs["run_kwargs"]["request_context"]
    assert request_context.goal_mode_active is True
    assert ACTIVE_GOAL_RUNTIME_BLOCK_NAME in request_context.runtime_prompt_blocks
    assert any(
        block.startswith(f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>") for block in request_context.user_prompt_reminder_blocks
    )
    finish_run.assert_awaited_once_with(run_id="run_1", status="completed")
    checkpoint.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id=root_call_id,
        goal_id="goal_1",
        expected_goal_version=2,
    )
    assert result is terminal_snapshot
    enforce_contract.assert_awaited_once_with("goal_1", root_call_id)


def test_goal_progress_follow_up_prompt_includes_tactful_wait_guidance() -> None:
    prompt = goal_progress_follow_up_prompt(_snapshot())

    assert "tactful timing" in prompt
    assert "durable wait or delay" in prompt
    assert "re-arm the durable wait" in prompt
    assert "End this turn in a declared state" in prompt
    assert "wait for another user message" not in prompt
    assert "sleep" not in prompt


def test_goal_progress_follow_up_prompt_includes_check_now_seed_note() -> None:
    seed_note = "The user requested an immediate re-check."

    prompt = goal_progress_follow_up_prompt(_snapshot("waiting"), seed_note=seed_note)

    assert prompt.startswith(f"{seed_note}\n\nContinue working on the active goal.")


def test_goal_progress_follow_up_prompt_preserves_wake_reason_and_payload() -> None:
    payload = {"deadline_at": "2026-07-30T12:00:00"}

    prompt = goal_progress_follow_up_prompt(
        _snapshot(),
        wake_reason="deadline_overdue",
        wake_payload=payload,
    )

    assert "<goal_wake>" in prompt
    assert '"reason":"deadline_overdue"' in prompt
    assert '"payload":{"deadline_at":"2026-07-30T12:00:00"}' in prompt


async def test_run_goal_progress_follow_up_can_start_from_waiting_when_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_progress_follow_up

    snapshot = _snapshot(status="waiting")
    terminal_snapshot = _snapshot(status="completed", version=3)
    monkeypatch.setattr(
        goal_progress_follow_up.ConversationService,
        "get_run_by_root_call_id",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        goal_progress_follow_up.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent_1")),
    )
    monkeypatch.setattr(goal_progress_follow_up, "start_conversation_run", AsyncMock(return_value="run_1"))
    monkeypatch.setattr(goal_progress_follow_up, "finish_conversation_run_best_effort", AsyncMock())
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_progress_follow_up_part_id("goal_1", 2),
            skipped=False,
            root_call_id=goal_progress_follow_up_call_id("goal_1", 2),
        )
    )
    checkpoint = AsyncMock(return_value=_checkpoint_result(terminal_snapshot))
    monkeypatch.setattr(goal_progress_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_progress_follow_up, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(
        goal_progress_follow_up,
        "enforce_goal_turn_contract",
        AsyncMock(return_value=terminal_snapshot),
    )
    _stub_follow_up_contexts(monkeypatch, goal_progress_follow_up, snapshot)

    wake_payload = {"deadline_at": "2026-07-30T12:00:00"}
    result = await run_goal_progress_follow_up(
        snapshot,
        allow_waiting_start=True,
        wake_reason="deadline_overdue",
        wake_payload=wake_payload,
    )

    assert result is terminal_snapshot
    trigger_follow_up.assert_awaited_once()
    assert trigger_follow_up.await_args.kwargs["extra_metadata"] == {
        "goal_id": "goal_1",
        "goal_version": 2,
        "wake_reason": "deadline_overdue",
        "wake_payload": wake_payload,
    }
    assert '"reason":"deadline_overdue"' in trigger_follow_up.await_args.kwargs["prompt"]
    assert '"deadline_at":"2026-07-30T12:00:00"' in trigger_follow_up.await_args.kwargs["prompt"]
    checkpoint.assert_awaited_once()


async def test_run_goal_progress_follow_up_rejects_revised_start_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_progress_follow_up

    snapshot = _snapshot(status="waiting", version=2)
    revised = _snapshot(status="waiting", version=3)
    trigger_follow_up = AsyncMock()
    monkeypatch.setattr(goal_progress_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    _stub_follow_up_contexts(monkeypatch, goal_progress_follow_up, revised)

    result = await run_goal_progress_follow_up(
        snapshot,
        allow_waiting_start=True,
        expected_start_version=2,
    )

    assert result is revised
    trigger_follow_up.assert_not_awaited()


async def test_run_goal_progress_follow_up_does_not_start_from_waiting_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_progress_follow_up

    create_progress_run = AsyncMock()
    monkeypatch.setattr(goal_progress_follow_up, "_create_progress_run", create_progress_run)

    snapshot = _snapshot(status="waiting")
    result = await run_goal_progress_follow_up(snapshot)

    assert result is snapshot
    create_progress_run.assert_not_awaited()


async def test_run_goal_progress_follow_up_propagates_background_run_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_progress_follow_up

    snapshot = _snapshot()
    conflict = GoalBackgroundRunInFlightError(
        conversation_id="conv_1",
        active_run=SimpleNamespace(id="run_active", root_call_id="root_active"),
    )
    record_checkpoint = AsyncMock()
    _stub_follow_up_contexts(monkeypatch, goal_progress_follow_up, snapshot)
    monkeypatch.setattr(goal_progress_follow_up, "ensure_goal_background_run_slot", AsyncMock(side_effect=conflict))
    monkeypatch.setattr(goal_progress_follow_up.GoalService, "record_checkpoint", record_checkpoint)

    with pytest.raises(GoalBackgroundRunInFlightError):
        await run_goal_progress_follow_up(snapshot)

    record_checkpoint.assert_not_awaited()


async def test_run_goal_progress_follow_up_passes_reason_key_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_progress_follow_up

    snapshot = _snapshot()
    terminal_snapshot = _snapshot(status="completed", version=3)
    reason_key = "artifact_action:ctx_action_art_1_sent"
    root_call_id = goal_progress_follow_up_call_id("goal_1", 2, reason_key=reason_key)
    seed_part_id = goal_progress_follow_up_part_id("goal_1", 2, reason_key=reason_key)
    monkeypatch.setattr(
        goal_progress_follow_up.ConversationService,
        "get_run_by_root_call_id",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        goal_progress_follow_up.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent_1")),
    )
    monkeypatch.setattr(goal_progress_follow_up, "start_conversation_run", AsyncMock(return_value="run_1"))
    monkeypatch.setattr(goal_progress_follow_up, "finish_conversation_run_best_effort", AsyncMock())
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=seed_part_id,
            skipped=False,
            root_call_id=root_call_id,
        )
    )
    monkeypatch.setattr(goal_progress_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(
        goal_progress_follow_up,
        "checkpoint_active_goal_after_completed_run_result",
        AsyncMock(return_value=_checkpoint_result(terminal_snapshot)),
    )
    monkeypatch.setattr(
        goal_progress_follow_up,
        "enforce_goal_turn_contract",
        AsyncMock(return_value=terminal_snapshot),
    )
    _stub_follow_up_contexts(monkeypatch, goal_progress_follow_up, snapshot)

    result = await run_goal_progress_follow_up(snapshot, reason_key=reason_key)

    assert result is terminal_snapshot
    follow_up_kwargs = trigger_follow_up.await_args.kwargs
    assert follow_up_kwargs["seed_part_id"] == seed_part_id
    assert follow_up_kwargs["root_call_id"] == root_call_id
    assert follow_up_kwargs["extra_metadata"] == {
        "goal_id": "goal_1",
        "goal_version": 2,
        "reason_key": reason_key,
    }


async def test_run_goal_progress_follow_up_enforces_contract_when_controller_does_not_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_progress_follow_up

    snapshot = _snapshot()
    stalled_snapshot = _snapshot(version=3)
    parked_snapshot = _snapshot(status="waiting", version=3)
    monkeypatch.setattr(
        goal_progress_follow_up.ConversationService,
        "get_run_by_root_call_id",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        goal_progress_follow_up.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent_1")),
    )
    monkeypatch.setattr(goal_progress_follow_up, "start_conversation_run", AsyncMock(return_value="run_1"))
    monkeypatch.setattr(goal_progress_follow_up, "finish_conversation_run_best_effort", AsyncMock())
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_progress_follow_up_part_id("goal_1", 2),
            skipped=False,
            root_call_id=goal_progress_follow_up_call_id("goal_1", 2),
        )
    )
    checkpoint = AsyncMock(return_value=_checkpoint_result(stalled_snapshot, outcome="noop"))
    enforce_contract = AsyncMock(return_value=parked_snapshot)
    monkeypatch.setattr(goal_progress_follow_up, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_progress_follow_up, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_progress_follow_up, "enforce_goal_turn_contract", enforce_contract)
    _stub_follow_up_contexts(monkeypatch, goal_progress_follow_up, snapshot)

    result = await run_goal_progress_follow_up(snapshot)

    assert result is parked_snapshot
    trigger_follow_up.assert_awaited_once()
    enforce_contract.assert_awaited_once_with(
        "goal_1",
        goal_progress_follow_up_call_id("goal_1", 2),
    )


async def test_run_goal_progress_follow_up_blocks_when_turn_contract_setup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_progress_follow_up

    snapshot = _snapshot()
    current = _snapshot(version=3)
    blocked = _snapshot(status="blocked", version=4)
    monkeypatch.setattr(
        goal_progress_follow_up.ConversationService,
        "get_run_by_root_call_id",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        goal_progress_follow_up.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent_1")),
    )
    monkeypatch.setattr(goal_progress_follow_up, "start_conversation_run", AsyncMock(return_value="run_1"))
    monkeypatch.setattr(goal_progress_follow_up, "finish_conversation_run_best_effort", AsyncMock())
    monkeypatch.setattr(
        goal_progress_follow_up,
        "trigger_agent_follow_up",
        AsyncMock(
            return_value=AgentFollowUpResult(
                seed_part_id=goal_progress_follow_up_part_id("goal_1", 2),
                skipped=False,
                root_call_id=goal_progress_follow_up_call_id("goal_1", 2),
            )
        ),
    )
    monkeypatch.setattr(
        goal_progress_follow_up,
        "checkpoint_active_goal_after_completed_run_result",
        AsyncMock(return_value=_checkpoint_result(current)),
    )
    monkeypatch.setattr(
        goal_progress_follow_up,
        "enforce_goal_turn_contract",
        AsyncMock(side_effect=RuntimeError("recheck enqueue failed")),
    )
    record_checkpoint = AsyncMock(return_value=blocked)
    monkeypatch.setattr(goal_progress_follow_up.GoalService, "record_checkpoint", record_checkpoint)
    _stub_follow_up_contexts(monkeypatch, goal_progress_follow_up, snapshot)

    result = await run_goal_progress_follow_up(snapshot)

    assert result is blocked
    failure = record_checkpoint.await_args.args[1]
    assert failure.expected_version == 3
    assert failure.outcome == "block"
    assert failure.metadata["error"]["error_type"] == "RuntimeError"


async def test_run_goal_progress_follow_up_uses_fresh_snapshot_when_tool_advanced_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_progress_follow_up

    snapshot = _snapshot()
    changed_snapshot = _snapshot(status="waiting", version=3)
    monkeypatch.setattr(
        goal_progress_follow_up.ConversationService,
        "get_run_by_root_call_id",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        goal_progress_follow_up.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent_1")),
    )
    monkeypatch.setattr(goal_progress_follow_up, "start_conversation_run", AsyncMock(return_value="run_1"))
    monkeypatch.setattr(goal_progress_follow_up, "finish_conversation_run_best_effort", AsyncMock())
    monkeypatch.setattr(
        goal_progress_follow_up,
        "trigger_agent_follow_up",
        AsyncMock(
            return_value=AgentFollowUpResult(
                seed_part_id=goal_progress_follow_up_part_id("goal_1", 2),
                skipped=False,
                root_call_id=goal_progress_follow_up_call_id("goal_1", 2),
            )
        ),
    )
    monkeypatch.setattr(
        goal_progress_follow_up,
        "checkpoint_active_goal_after_completed_run_result",
        AsyncMock(return_value=GoalCheckpointRunResult("stale", None)),
    )
    enforce_contract = AsyncMock(return_value=changed_snapshot)
    monkeypatch.setattr(goal_progress_follow_up, "enforce_goal_turn_contract", enforce_contract)
    _stub_follow_up_contexts(monkeypatch, goal_progress_follow_up, snapshot)

    result = await run_goal_progress_follow_up(snapshot)

    assert result is changed_snapshot
    enforce_contract.assert_awaited_once()


async def test_run_goal_progress_follow_up_blocks_when_progress_run_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_progress_follow_up

    snapshot = _snapshot()
    blocked_snapshot = _snapshot(status="blocked", version=3)
    create_progress_run = AsyncMock(side_effect=RuntimeError("database unavailable"))
    finish_run = AsyncMock()
    record_checkpoint = AsyncMock(return_value=blocked_snapshot)
    warning = Mock()
    monkeypatch.setattr(goal_progress_follow_up, "_create_progress_run", create_progress_run)
    monkeypatch.setattr(goal_progress_follow_up, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(goal_progress_follow_up.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_progress_follow_up.logger, "warning", warning)
    _stub_follow_up_contexts(monkeypatch, goal_progress_follow_up, snapshot)

    result = await run_goal_progress_follow_up(snapshot)

    assert result is blocked_snapshot
    finish_run.assert_not_awaited()
    record_checkpoint.assert_awaited_once()
    goal_id, blocked_checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert blocked_checkpoint.expected_version == snapshot.goal.version
    assert blocked_checkpoint.outcome == "block"
    assert blocked_checkpoint.summary == "Automatic goal progress failed."
    assert blocked_checkpoint.metadata["error"]["error_type"] == "RuntimeError"
    warning.assert_called_once()


def test_goal_progress_follow_up_prompt_lists_open_criteria_only() -> None:
    prompt = goal_progress_follow_up_prompt(_snapshot())

    assert "Continue working on the active goal." in prompt
    assert "Provide the final summary" in prompt
    assert "Draft checklist" not in prompt
    assert "without violating the rules above" in prompt
