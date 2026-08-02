from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.database.base import ConversationPartData
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.goals.turn_context import add_goal_prompt_blocks
from framework.prompts.runtime_block_names import ACTIVE_GOAL_RUNTIME_BLOCK_NAME, GOAL_MODE_PROMPT_BLOCK_NAME
from framework.services.goal_background_run_guard import GoalBackgroundRunInFlightError
from framework.services.goal_checkpoint_controller import GoalCheckpointRunResult
from framework.services.goal_continuation_runner import (
    GoalWakeFollowUpError,
    goal_wake_follow_up_call_id,
    goal_wake_follow_up_part_id,
    run_goal_wake_follow_up,
)
from framework.services.goal_follow_up_context import GoalFollowUpContext
from framework.services.goal_service import GoalContinuationRequestRecord
from framework.services.root_agent_follow_up_service import AgentFollowUpResult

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
    metadata: dict[str, object] | None = None,
) -> GoalContinuationRequestRecord:
    callback_metadata: dict[str, object] = {
        "message_id": "msg_1",
        "wake": {
            "reason": "event_fired",
            "payload": {"idempotency_key": "reply_1", "metadata": metadata or {}},
        },
    }
    if metadata is not None:
        callback_metadata.update(metadata)
    return GoalContinuationRequestRecord(
        snapshot=_snapshot(status=status),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type=event_type,
        summary="Reply webhook received",
        source_event_id="reply_1",
        actor_id="workflow_run_1",
        metadata=callback_metadata,
        continuation_status=continuation_status,
    )


def _checkpoint_result(snapshot: GoalSnapshot | None, outcome: str = "checkpointed") -> GoalCheckpointRunResult:
    return GoalCheckpointRunResult(outcome, snapshot)


def _follow_up_context(snapshot: GoalSnapshot) -> GoalFollowUpContext:
    request_context = RuntimeContext()
    add_goal_prompt_blocks(request_context, snapshot=snapshot)
    return GoalFollowUpContext(
        snapshot=snapshot,
        request_context=request_context,
    )


def test_continuation_prompt_scopes_workflow_terminal_state() -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record(metadata={"terminalState": "COMPLETED_GOAL", "branchId": "reply_received"})

    prompt = goal_continuation_runner._continuation_prompt(record)

    assert "COMPLETED_GOAL" in prompt
    assert "Workflow terminal fields" in prompt
    assert "not the AgentFlow goal status" in prompt
    assert "not completion evidence by themselves" in prompt
    assert "End this turn in a declared state" in prompt
    assert "wait for another user message" not in prompt


def test_system_recheck_prompt_teaches_the_turn_contract() -> None:
    from framework.services import goal_continuation_runner

    prompt = goal_continuation_runner._continuation_prompt(
        _callback_record(
            metadata={
                "wake": {
                    "reason": "system_recheck",
                    "payload": {"purpose": "System re-check"},
                }
            }
        )
    )

    assert "Your previous turn ended without a declared state" in prompt
    assert "arming a durable wait" in prompt
    assert "completing with evidence" in prompt


def test_continuation_trigger_display_uses_wait_event_metadata() -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record(
        metadata={
            "wakeResult": {"branchId": "reply_received", "waitType": "event"},
            "waitSignature": {
                "config": {
                    "branches": [
                        {
                            "id": "reply_received",
                            "label": "Reply received",
                            "waitType": "event",
                            "source": "mail",
                            "eventType": "email_received",
                        },
                        {
                            "id": "check_in",
                            "label": "Check in and reassess",
                            "waitType": "timer",
                        },
                    ]
                }
            },
            "trigger_link": {
                "label": "Open source",
                "url": "https://mail.google.com/mail/u/0/#inbox/thread_1",
            },
        }
    )

    assert goal_continuation_runner._continuation_trigger_display(record) == "Email received"
    assert goal_continuation_runner._continuation_trigger_metadata(record) == {
        "trigger_event_id": "mail.email_received",
        "trigger_link": {
            "label": "Open source",
            "url": "https://mail.google.com/mail/u/0/#inbox/thread_1",
        },
    }


def test_continuation_trigger_display_generalizes_event_labels() -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record(
        metadata={
            "wakeResult": {"branchId": "slack_confirmation", "waitType": "event"},
            "waitSignature": {
                "config": {
                    "branches": [
                        {
                            "id": "slack_confirmation",
                            "waitType": "event",
                            "source": "slack",
                            "eventType": "message_posted",
                        }
                    ]
                }
            },
        }
    )

    assert goal_continuation_runner._continuation_trigger_display(record) == "Slack message posted"


@pytest.mark.parametrize(
    ("metadata", "expected_error"),
    [
        (
            {
                "wakeResult": {"branchId": "reply_received", "waitType": "event"},
                "waitSignature": {
                    "config": {
                        "branches": [
                            {
                                "id": "reply_received",
                                "waitType": "event",
                                "source": " mail ",
                                "eventType": "email_received",
                            }
                        ]
                    }
                },
            },
            "waitSignature.config.source cannot contain surrounding whitespace",
        ),
        (
            {
                "wakeResult": {"branchId": "unknown_branch", "waitType": "event"},
                "waitSignature": {
                    "config": {
                        "branches": [
                            {
                                "id": "reply_received",
                                "waitType": "event",
                                "source": "mail",
                                "eventType": "email_received",
                            }
                        ]
                    }
                },
            },
            "wakeResult.branchId 'unknown_branch' does not match any stored wait branch",
        ),
        (
            {"wakeResult": {"branchId": "reply_received", "waitType": "event"}},
            "wakeResult.branchId requires waitSignature.config",
        ),
    ],
    ids=["malformed-event-identity", "unknown-branch-id", "missing-wait-config"],
)
async def test_run_goal_wake_follow_up_records_invalid_persisted_wait_provenance(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, object],
    expected_error: str,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record(metadata=metadata)
    trigger_follow_up = AsyncMock()
    finish_run = AsyncMock()
    record_failure = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(goal_continuation_runner, "_record_follow_up_failure", record_failure)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", AsyncMock())
    _stub_follow_up_context(monkeypatch, goal_continuation_runner, record.snapshot)
    monkeypatch.setattr(goal_continuation_runner, "_create_continuation_run", AsyncMock(return_value="run_1"))

    with pytest.raises(GoalWakeFollowUpError) as exc_info:
        await run_goal_wake_follow_up(record)

    assert isinstance(exc_info.value.__cause__, ToolError)
    trigger_follow_up.assert_not_awaited()
    error = record_failure.await_args.args[1]
    finish_run.assert_awaited_once_with(run_id="run_1", status="failed", error_info=error)
    assert expected_error in error["error_message"]


def _stub_follow_up_context(
    monkeypatch: pytest.MonkeyPatch,
    module: object,
    snapshot: GoalSnapshot,
    *,
    contract_snapshot: GoalSnapshot | None = None,
) -> None:
    monkeypatch.setattr(module, "ensure_goal_background_run_slot", AsyncMock(return_value=None))
    monkeypatch.setattr(module, "enforce_goal_background_turn_budget", AsyncMock(return_value=None))

    async def _load_goal_follow_up_context(*, conversation_id: str, goal_id: str | None = None) -> GoalFollowUpContext:
        assert conversation_id == snapshot.goal.conversation_id
        assert goal_id == snapshot.goal.id
        return _follow_up_context(snapshot)

    monkeypatch.setattr(module, "load_goal_follow_up_context", _load_goal_follow_up_context)
    monkeypatch.setattr(
        module,
        "enforce_goal_turn_contract",
        AsyncMock(return_value=contract_snapshot or snapshot),
    )


def _stub_run_lifecycle(monkeypatch: pytest.MonkeyPatch, module: object) -> AsyncMock:
    create_run = AsyncMock(return_value="run_1")
    monkeypatch.setattr(module, "_create_continuation_run", create_run)
    monkeypatch.setattr(module, "finish_conversation_run_best_effort", AsyncMock())
    return create_run


async def test_run_goal_wake_follow_up_runs_root_agent_and_checkpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_wake_follow_up_part_id(record),
            skipped=False,
            root_call_id="root_1",
        )
    )
    checkpoint_snapshot = _snapshot(status="completed")
    checkpoint = AsyncMock(return_value=_checkpoint_result(checkpoint_snapshot))
    complete_continuation = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    _stub_follow_up_context(
        monkeypatch,
        goal_continuation_runner,
        record.snapshot,
        contract_snapshot=checkpoint_snapshot,
    )
    _stub_run_lifecycle(monkeypatch, goal_continuation_runner)

    result = await run_goal_wake_follow_up(record)

    trigger_follow_up.assert_awaited_once()
    follow_up_kwargs = trigger_follow_up.await_args.kwargs
    assert follow_up_kwargs["conversation_id"] == "conv_1"
    assert follow_up_kwargs["seed_part_id"] == goal_wake_follow_up_part_id(record)
    assert follow_up_kwargs["trigger_type"] == "goal_wake"
    assert follow_up_kwargs["trigger_display"] == "Reply webhook received"
    assert follow_up_kwargs["call_id_prefix"] == "goal_wake"
    assert follow_up_kwargs["root_call_id"] == goal_wake_follow_up_call_id(record)
    assert follow_up_kwargs["conversation_run_id"] == "run_1"
    assert follow_up_kwargs["run_on_duplicate_seed"] is True
    assert follow_up_kwargs["extra_metadata"] == {
        "goal_id": "goal_1",
        "continuation_id": "gcont_1",
        "source_event_id": "reply_1",
    }
    assert "Reply webhook received" in follow_up_kwargs["prompt"]
    assert "msg_1" in follow_up_kwargs["prompt"]
    assert '"reason":"event_fired"' in follow_up_kwargs["prompt"]
    assert '"idempotency_key":"reply_1"' in follow_up_kwargs["prompt"]

    run_kwargs = follow_up_kwargs["run_kwargs"]
    assert run_kwargs["enable_reflection"] is True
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


async def test_run_goal_wake_follow_up_defers_before_completing_when_run_is_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    active_run = SimpleNamespace(id="run_active", root_call_id="root_active")
    guard_error = GoalBackgroundRunInFlightError(conversation_id="conv_1", active_run=active_run)
    ensure_slot = AsyncMock(side_effect=guard_error)
    complete_continuation = AsyncMock()
    load_context = AsyncMock()
    trigger_follow_up = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "ensure_goal_background_run_slot", ensure_slot)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner, "load_goal_follow_up_context", load_context)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)

    with pytest.raises(GoalBackgroundRunInFlightError):
        await run_goal_wake_follow_up(record)

    ensure_slot.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id=goal_wake_follow_up_call_id(record),
    )
    complete_continuation.assert_not_awaited()
    load_context.assert_not_awaited()
    trigger_follow_up.assert_not_awaited()


async def test_run_goal_wake_follow_up_allows_non_terminal_next_iteration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_wake_follow_up_part_id(record),
            skipped=False,
            root_call_id="root_1",
        )
    )
    checkpoint_snapshot = _snapshot(status="waiting")
    checkpoint = AsyncMock(return_value=_checkpoint_result(checkpoint_snapshot))
    complete_continuation = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    _stub_follow_up_context(
        monkeypatch,
        goal_continuation_runner,
        record.snapshot,
        contract_snapshot=checkpoint_snapshot,
    )
    _stub_run_lifecycle(monkeypatch, goal_continuation_runner)

    result = await run_goal_wake_follow_up(record)

    checkpoint.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
    )
    complete_continuation.assert_awaited_once_with("gcont_1")
    assert result is checkpoint_snapshot
    assert result.goal.status == "waiting"


async def test_run_goal_wake_follow_up_accepts_agent_goal_tool_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    root_call_id = goal_wake_follow_up_call_id(record)
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_wake_follow_up_part_id(record),
            skipped=False,
            root_call_id=root_call_id,
        )
    )
    checkpoint = AsyncMock(return_value=_checkpoint_result(None, outcome="stale"))
    completed_snapshot = _snapshot(status="completed")
    completed_snapshot.goal.version = 3
    complete_continuation = AsyncMock()
    record_failure = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "get_goal", AsyncMock(return_value=completed_snapshot))
    monkeypatch.setattr(goal_continuation_runner, "_record_follow_up_failure", record_failure)
    monkeypatch.setattr(
        goal_continuation_runner.ConversationService,
        "get_conversation_parts",
        AsyncMock(
            return_value=[
                ConversationPartData(
                    id="call_1__response",
                    conversation_id="conv_1",
                    part_type="tool_response",
                    seq=10,
                    call_id="call_1",
                    parent_call_id=root_call_id,
                    root_call_id=root_call_id,
                    tool_name="complete_goal",
                    status="completed",
                    output_data={
                        "result": "checkpointed",
                        "goal_id": "goal_1",
                        "status": "completed",
                        "version": 3,
                    },
                )
            ]
        ),
    )
    _stub_follow_up_context(
        monkeypatch,
        goal_continuation_runner,
        record.snapshot,
        contract_snapshot=completed_snapshot,
    )
    _stub_run_lifecycle(monkeypatch, goal_continuation_runner)

    result = await run_goal_wake_follow_up(record)

    checkpoint.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id=root_call_id,
        goal_id="goal_1",
        expected_goal_version=2,
    )
    goal_continuation_runner.ConversationService.get_conversation_parts.assert_not_awaited()
    record_failure.assert_not_awaited()
    complete_continuation.assert_awaited_once_with("gcont_1")
    assert result is completed_snapshot


async def test_run_goal_wake_follow_up_accepts_agent_goal_wait_tool_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    root_call_id = goal_wake_follow_up_call_id(record)
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_wake_follow_up_part_id(record),
            skipped=False,
            root_call_id=root_call_id,
        )
    )
    checkpoint = AsyncMock(return_value=_checkpoint_result(None, outcome="stale"))
    waiting_snapshot = _snapshot(status="waiting")
    waiting_snapshot.goal.version = 4
    complete_continuation = AsyncMock()
    record_failure = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "get_goal", AsyncMock(return_value=waiting_snapshot))
    monkeypatch.setattr(goal_continuation_runner, "_record_follow_up_failure", record_failure)
    monkeypatch.setattr(
        goal_continuation_runner.ConversationService,
        "get_conversation_parts",
        AsyncMock(
            return_value=[
                ConversationPartData(
                    id="call_checkpoint__response",
                    conversation_id="conv_1",
                    part_type="tool_response",
                    seq=10,
                    call_id="call_checkpoint",
                    parent_call_id=root_call_id,
                    root_call_id=root_call_id,
                    tool_name="checkpoint_goal",
                    status="completed",
                    output_data={
                        "result": "checkpointed",
                        "goal_id": "goal_1",
                        "status": "in_progress",
                        "version": 3,
                    },
                ),
                ConversationPartData(
                    id="call_wait__response",
                    conversation_id="conv_1",
                    part_type="tool_response",
                    seq=11,
                    call_id="call_wait",
                    parent_call_id=root_call_id,
                    root_call_id=root_call_id,
                    tool_name="wait_for_any",
                    status="completed",
                    output_data={
                        "goal_id": "goal_1",
                        "status": "waiting",
                        "goal_version": 4,
                    },
                ),
            ]
        ),
    )
    _stub_follow_up_context(
        monkeypatch,
        goal_continuation_runner,
        record.snapshot,
        contract_snapshot=waiting_snapshot,
    )
    _stub_run_lifecycle(monkeypatch, goal_continuation_runner)

    result = await run_goal_wake_follow_up(record)

    checkpoint.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id=root_call_id,
        goal_id="goal_1",
        expected_goal_version=2,
    )
    record_failure.assert_not_awaited()
    complete_continuation.assert_awaited_once_with("gcont_1")
    assert result is waiting_snapshot


async def test_run_goal_wake_follow_up_does_not_chain_another_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_wake_follow_up_part_id(record),
            skipped=False,
            root_call_id="root_1",
        )
    )
    checkpoint_snapshot = _snapshot(status="in_progress")
    progress_snapshot = _snapshot(status="completed")
    checkpoint = AsyncMock(return_value=_checkpoint_result(checkpoint_snapshot))
    complete_continuation = AsyncMock()
    enforce_contract = AsyncMock(return_value=progress_snapshot)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    _stub_follow_up_context(monkeypatch, goal_continuation_runner, record.snapshot)
    monkeypatch.setattr(goal_continuation_runner, "enforce_goal_turn_contract", enforce_contract)
    _stub_run_lifecycle(monkeypatch, goal_continuation_runner)

    result = await run_goal_wake_follow_up(record)

    complete_continuation.assert_awaited_once_with("gcont_1")
    enforce_contract.assert_awaited_once_with("goal_1", "root_1")
    assert result is progress_snapshot


async def test_run_goal_wake_follow_up_noops_for_ignored_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    trigger_follow_up = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)

    result = await run_goal_wake_follow_up(_callback_record(event_type="continuation_ignored"))

    trigger_follow_up.assert_not_awaited()
    assert result is None


async def test_run_goal_wake_follow_up_allows_duplicate_seed_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_wake_follow_up_part_id(record),
            skipped=True,
            root_call_id=None,
        )
    )
    checkpoint = AsyncMock()
    complete_continuation = AsyncMock()
    enforce_contract = AsyncMock(return_value=record.snapshot)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    _stub_follow_up_context(monkeypatch, goal_continuation_runner, record.snapshot)
    monkeypatch.setattr(goal_continuation_runner, "enforce_goal_turn_contract", enforce_contract)
    _stub_run_lifecycle(monkeypatch, goal_continuation_runner)

    result = await run_goal_wake_follow_up(record)

    trigger_follow_up.assert_awaited_once()
    assert trigger_follow_up.await_args.kwargs["run_on_duplicate_seed"] is True
    checkpoint.assert_not_awaited()
    complete_continuation.assert_awaited_once_with("gcont_1")
    enforce_contract.assert_awaited_once_with("goal_1", goal_wake_follow_up_call_id(record))
    assert result is record.snapshot


async def test_run_goal_wake_follow_up_noops_for_terminal_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_continuation_runner

    trigger_follow_up = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)

    result = await run_goal_wake_follow_up(_callback_record(status="completed"))

    trigger_follow_up.assert_not_awaited()
    assert result is None


async def test_run_goal_wake_follow_up_blocks_goal_for_failed_follow_up(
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
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    checkpoint = AsyncMock()
    complete_continuation = AsyncMock()
    record_checkpoint = AsyncMock(return_value=_snapshot(status="blocked"))
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    finish_run = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "get_goal", AsyncMock(return_value=record.snapshot))
    monkeypatch.setattr(goal_continuation_runner.GoalService, "record_checkpoint", record_checkpoint)
    _stub_follow_up_context(monkeypatch, goal_continuation_runner, record.snapshot)
    monkeypatch.setattr(goal_continuation_runner, "_create_continuation_run", AsyncMock(return_value="run_1"))

    with pytest.raises(GoalWakeFollowUpError, match="follow-up run failed"):
        await run_goal_wake_follow_up(record)

    checkpoint.assert_not_awaited()
    complete_continuation.assert_awaited_once_with("gcont_1")
    finish_run.assert_awaited_once_with(run_id="run_1", status="failed", error_info={"message": "boom"})
    record_checkpoint.assert_awaited_once()
    goal_id, blocked_checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert blocked_checkpoint.expected_version == record.snapshot.goal.version
    assert blocked_checkpoint.outcome == "block"
    assert blocked_checkpoint.metadata["error"] == {"message": "boom"}


async def test_run_goal_wake_follow_up_returns_blocked_goal_when_trigger_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(side_effect=RuntimeError("runner exploded"))
    finish_run = AsyncMock()
    record_checkpoint = AsyncMock(return_value=_snapshot(status="blocked"))
    complete_continuation = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "get_goal", AsyncMock(return_value=record.snapshot))
    monkeypatch.setattr(goal_continuation_runner.GoalService, "record_checkpoint", record_checkpoint)
    _stub_follow_up_context(monkeypatch, goal_continuation_runner, record.snapshot)
    monkeypatch.setattr(goal_continuation_runner, "_create_continuation_run", AsyncMock(return_value="run_1"))

    with pytest.raises(GoalWakeFollowUpError, match="follow-up run failed"):
        await run_goal_wake_follow_up(record)

    finish_run.assert_awaited_once_with(
        run_id="run_1",
        status="failed",
        error_info={
            "error_type": "RuntimeError",
            "error_message": "runner exploded",
        },
    )
    complete_continuation.assert_awaited_once_with("gcont_1")
    record_checkpoint.assert_awaited_once()
    blocked_checkpoint = record_checkpoint.await_args.args[1]
    assert blocked_checkpoint.metadata["error"]["error_type"] == "RuntimeError"


async def test_run_goal_wake_follow_up_blocks_goal_without_root_call_id(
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
    finish_run = AsyncMock()
    record_checkpoint = AsyncMock(return_value=_snapshot(status="blocked"))
    complete_continuation = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_continuation_runner, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "get_goal", AsyncMock(return_value=record.snapshot))
    monkeypatch.setattr(goal_continuation_runner.GoalService, "record_checkpoint", record_checkpoint)
    _stub_follow_up_context(monkeypatch, goal_continuation_runner, record.snapshot)
    monkeypatch.setattr(goal_continuation_runner, "_create_continuation_run", AsyncMock(return_value="run_1"))

    with pytest.raises(GoalWakeFollowUpError, match="root call id"):
        await run_goal_wake_follow_up(record)

    checkpoint.assert_not_awaited()
    complete_continuation.assert_awaited_once_with("gcont_1")
    assert finish_run.await_args.kwargs["run_id"] == "run_1"
    assert finish_run.await_args.kwargs["status"] == "failed"
    assert finish_run.await_args.kwargs["error_info"]["error_type"] == "MissingRootCallId"
    record_checkpoint.assert_awaited_once()
    blocked_checkpoint = record_checkpoint.await_args.args[1]
    assert blocked_checkpoint.metadata["error"]["error_type"] == "MissingRootCallId"


async def test_run_goal_wake_follow_up_enforces_contract_without_controller_checkpoint(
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
    checkpoint = AsyncMock(return_value=_checkpoint_result(None, outcome="no_visible_turn"))
    complete_continuation = AsyncMock()
    parked_snapshot = _snapshot(status="waiting")
    enforce_contract = AsyncMock(return_value=parked_snapshot)
    get_parts = AsyncMock(return_value=[])
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "checkpoint_active_goal_after_completed_run_result", checkpoint)
    monkeypatch.setattr(goal_continuation_runner.ConversationService, "get_conversation_parts", get_parts)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    _stub_follow_up_context(monkeypatch, goal_continuation_runner, record.snapshot)
    monkeypatch.setattr(goal_continuation_runner, "enforce_goal_turn_contract", enforce_contract)
    _stub_run_lifecycle(monkeypatch, goal_continuation_runner)

    result = await run_goal_wake_follow_up(record)

    assert result is parked_snapshot
    complete_continuation.assert_awaited_once_with("gcont_1")
    get_parts.assert_not_awaited()
    enforce_contract.assert_awaited_once_with("goal_1", "root_1")


async def test_run_goal_wake_follow_up_blocks_when_turn_contract_setup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    current = _snapshot(status="in_progress")
    current = current.model_copy(update={"goal": current.goal.model_copy(update={"version": 3})})
    blocked = current.model_copy(update={"goal": current.goal.model_copy(update={"status": "blocked", "version": 4})})
    monkeypatch.setattr(
        goal_continuation_runner,
        "trigger_agent_follow_up",
        AsyncMock(
            return_value=AgentFollowUpResult(
                seed_part_id="msg_seed",
                skipped=False,
                root_call_id="root_1",
            )
        ),
    )
    monkeypatch.setattr(
        goal_continuation_runner,
        "checkpoint_active_goal_after_completed_run_result",
        AsyncMock(return_value=_checkpoint_result(current)),
    )
    record_checkpoint = AsyncMock(return_value=blocked)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "get_goal", AsyncMock(return_value=current))
    monkeypatch.setattr(goal_continuation_runner.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", AsyncMock())
    _stub_follow_up_context(monkeypatch, goal_continuation_runner, record.snapshot)
    monkeypatch.setattr(
        goal_continuation_runner,
        "enforce_goal_turn_contract",
        AsyncMock(side_effect=RuntimeError("recheck enqueue failed")),
    )
    _stub_run_lifecycle(monkeypatch, goal_continuation_runner)

    with pytest.raises(GoalWakeFollowUpError, match="turn-contract enforcement failed"):
        await run_goal_wake_follow_up(record)

    failure = record_checkpoint.await_args.args[1]
    assert failure.expected_version == 3
    assert failure.outcome == "block"
    assert failure.metadata["error"]["error_type"] == "RuntimeError"


async def test_run_goal_wake_follow_up_raises_when_failure_state_cannot_be_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    record = _callback_record()
    trigger_follow_up = AsyncMock(side_effect=RuntimeError("runner exploded"))
    finish_run = AsyncMock()
    get_goal = AsyncMock(return_value=record.snapshot)
    record_checkpoint = AsyncMock(side_effect=RuntimeError("checkpoint failed"))
    complete_continuation = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "get_goal", get_goal)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "record_checkpoint", record_checkpoint)
    _stub_follow_up_context(monkeypatch, goal_continuation_runner, record.snapshot)
    monkeypatch.setattr(goal_continuation_runner, "_create_continuation_run", AsyncMock(return_value="run_1"))

    with pytest.raises(GoalWakeFollowUpError, match="follow-up run failed"):
        await run_goal_wake_follow_up(record)

    finish_run.assert_awaited_once()
    complete_continuation.assert_awaited_once_with("gcont_1")
    get_goal.assert_awaited_once_with("goal_1")
    record_checkpoint.assert_awaited_once()
