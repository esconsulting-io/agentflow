from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from framework.budget import tenant_budget_context
from framework.exceptions import ToolError, ToolValidationError
from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GoalContinuationData, GoalContractError, GoalRunData, GoalSnapshot
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from tools.goals import lifecycle
from tools.goals.lifecycle import (
    cancel_wait,
    checkpoint_goal,
    complete_goal,
    start_goal,
    update_goal,
    update_goal_criteria,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 7, 3, 12, 0, 0)


def _snapshot(status: str = "waiting") -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Wait for the attendee to accept",
            status=status,
            version=3,
            extra_metadata={},
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _active_continuation(**overrides: object) -> GoalContinuationData:
    data: dict[str, object] = {
        "id": "gcont_1",
        "goal_id": "goal_1",
        "conversation_id": "conv_1",
        "goal_version": 3,
        "status": "active",
        "summary": "Waiting for calendar acceptance",
        "wait_kind": "wait_for_any",
        "expected_event": {"waitType": "race"},
        "idempotency_key": "goal_runtime:wait_for_any:abc",
        "extra_metadata": {},
        "created_at": _now(),
        "updated_at": _now(),
    }
    data.update(overrides)
    return GoalContinuationData(**data)


def _runtime_kwargs() -> dict[str, ToolRuntimeContext]:
    return {
        "runtime": build_tool_runtime_context(
            call_id="tool_call_1",
            conversation_id="conv_1",
            user_id="auth0|user_1",
            request_context=RuntimeContext(budget_context=tenant_budget_context("tenant_1")),
        )
    }


def _enable_goal_feature(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lifecycle, "get_tenant_id", lambda: "tenant_1")
    monkeypatch.setattr(lifecycle, "require_goal_feature_enabled", lambda _tenant_id: None)


async def test_continue_checkpoint_rejects_waiting_goal_with_active_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_goal_feature(monkeypatch)
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(lifecycle.GoalService, "list_continuations", AsyncMock(return_value=[_active_continuation()]))
    record_checkpoint = AsyncMock()
    monkeypatch.setattr(lifecycle.GoalService, "record_checkpoint", record_checkpoint)

    with pytest.raises(ToolError, match="durable continuation is still active"):
        await checkpoint_goal(outcome="continue", summary="Ready to continue.", **_runtime_kwargs())

    record_checkpoint.assert_not_awaited()


async def test_checkpoint_goal_cannot_cancel_paused_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_goal_feature(monkeypatch)
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=None))
    record_checkpoint = AsyncMock()
    monkeypatch.setattr(lifecycle.GoalService, "record_checkpoint", record_checkpoint)

    with pytest.raises(ToolError, match="requires an active goal"):
        await checkpoint_goal(
            outcome="cancel",
            status_message="Cancelled by agent.",
            **_runtime_kwargs(),
        )

    record_checkpoint.assert_not_awaited()


async def test_cancel_wait_closes_active_continuation_and_cues_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_goal_feature(monkeypatch)
    continuation = _active_continuation(
        wait_kind="system_recheck",
        summary="System re-check: the previous turn ended without a declared next step.",
    )
    closed = continuation.model_copy(update={"status": "cancelled"})
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(lifecycle.GoalService, "list_continuations", AsyncMock(return_value=[continuation]))
    close_continuation = AsyncMock(return_value=closed)
    monkeypatch.setattr(lifecycle.GoalService, "close_continuation", close_continuation)

    response = await cancel_wait(
        reason="The user confirmed the attendee accepted verbally.",
        metadata={"source": "user_turn"},
        **_runtime_kwargs(),
    )

    close_continuation.assert_awaited_once_with(
        "gcont_1",
        status="cancelled",
        actor_type="agent",
        actor_id="tool_call_1",
    )
    assert response["result"] == "wait_cancelled"
    assert response["cancelled_continuations"] == 1
    assert response["next_step"] == "checkpoint_goal"
    assert response["status"] == "waiting"
    assert response["metadata"] == {"source": "user_turn"}


async def test_cancel_wait_rejects_goal_without_active_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_goal_feature(monkeypatch)
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(lifecycle.GoalService, "list_continuations", AsyncMock(return_value=[]))
    close_continuation = AsyncMock()
    monkeypatch.setattr(lifecycle.GoalService, "close_continuation", close_continuation)

    with pytest.raises(ToolError, match="requires an active durable wait"):
        await cancel_wait(reason="No wait remains.", **_runtime_kwargs())

    close_continuation.assert_not_awaited()


async def test_update_goal_tool_records_definition_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_goal_feature(monkeypatch)
    updated = _snapshot("in_progress").model_copy(
        update={
            "goal": _snapshot("in_progress").goal.model_copy(
                update={
                    "objective": "Wait for acceptance and send the prep note",
                    "version": 4,
                    "extra_metadata": {"operating_boundaries": "Draft external messages before sending."},
                }
            )
        }
    )
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("in_progress")))
    update_goal_details = AsyncMock(return_value=updated)
    monkeypatch.setattr(lifecycle.GoalService, "update_goal_details", update_goal_details)

    response = await update_goal(
        summary="The user expanded the scope.",
        objective="Wait for acceptance and send the prep note",
        operating_boundaries="Draft external messages before sending.",
        **_runtime_kwargs(),
    )

    update_goal_details.assert_awaited_once()
    payload = update_goal_details.await_args.args[1]
    assert payload.expected_version == 3
    assert payload.actor_type == "agent"
    assert payload.actor_id == "tool_call_1"
    assert payload.summary == "The user expanded the scope."
    assert payload.objective == "Wait for acceptance and send the prep note"
    assert payload.metadata == {"operating_boundaries": "Draft external messages before sending."}
    assert payload.idempotency_key == "goal_update:goal_1:tool_call_1"
    assert response["result"] == "updated"
    assert response["version"] == 4


async def test_start_goal_rejects_timezone_deadline_with_wait_guidance(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_goal_feature(monkeypatch)
    create_goal = AsyncMock()
    monkeypatch.setattr(lifecycle.GoalService, "create_goal", create_goal)

    with pytest.raises(ToolError, match="Omit deadline_at for short reply/time waits"):
        await start_goal(
            objective="Send a test email and wait for a reply or timeout.",
            deadline_at=datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc),
            **_runtime_kwargs(),
        )

    create_goal.assert_not_awaited()


async def test_update_goal_criteria_accepts_nested_json_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_goal_feature(monkeypatch)
    updated = _snapshot("in_progress").model_copy(
        update={"goal": _snapshot("in_progress").goal.model_copy(update={"version": 4})}
    )
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("in_progress")))
    update_goal_criteria_service = AsyncMock(return_value=updated)
    monkeypatch.setattr(lifecycle.GoalService, "update_goal_criteria", update_goal_criteria_service)

    response = await update_goal_criteria(
        summary="Mark criteria satisfied from the latest user confirmation.",
        updates=[
            {
                "criterion_id": "gcrit_1",
                "status": "satisfied",
                "note": "Justin replied and no follow-up is needed.",
                "evidence_summary": "The user confirmed Justin replied and no follow-up should be sent.",
            }
        ],
        **_runtime_kwargs(),
    )

    update_goal_criteria_service.assert_awaited_once()
    payload = update_goal_criteria_service.await_args.kwargs
    assert payload["expected_version"] == 3
    assert payload["triggered_by_id"] == "tool_call_1"
    assert payload["criterion_updates"][0].criterion_id == "gcrit_1"
    assert payload["criterion_updates"][0].status == "satisfied"
    assert payload["criterion_updates"][0].evidence[0].source_id == "tool_call_1"
    assert response["result"] == "updated"
    assert response["version"] == 4


async def test_update_goal_criteria_rejects_malformed_nested_update(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_goal_feature(monkeypatch)
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("in_progress")))
    update_goal_criteria_service = AsyncMock()
    monkeypatch.setattr(lifecycle.GoalService, "update_goal_criteria", update_goal_criteria_service)

    with pytest.raises(ToolError, match="criterion_id"):
        await update_goal_criteria(
            summary="Bad criterion update.",
            updates=[{"status": "satisfied"}],
            **_runtime_kwargs(),
        )

    update_goal_criteria_service.assert_not_awaited()


async def test_continue_checkpoint_allows_waiting_goal_without_active_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_goal_feature(monkeypatch)
    updated = _snapshot("in_progress")
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(lifecycle.GoalService, "list_continuations", AsyncMock(return_value=[]))
    record_checkpoint = AsyncMock(return_value=updated)
    monkeypatch.setattr(lifecycle.GoalService, "record_checkpoint", record_checkpoint)

    response = await checkpoint_goal(
        outcome="continue",
        summary="The user replied with the missing details.",
        **_runtime_kwargs(),
    )

    record_checkpoint.assert_awaited_once()
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.outcome == "continue"
    assert response["status"] == "in_progress"


async def test_checkpoint_goal_accepts_nested_json_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_goal_feature(monkeypatch)
    updated = _snapshot("waiting").model_copy(
        update={"goal": _snapshot("waiting").goal.model_copy(update={"version": 4})}
    )
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("in_progress")))
    monkeypatch.setattr(lifecycle.GoalService, "list_continuations", AsyncMock(return_value=[]))
    record_checkpoint = AsyncMock(return_value=updated)
    monkeypatch.setattr(lifecycle.GoalService, "record_checkpoint", record_checkpoint)
    evidence = {
        "source_type": "tool_result",
        "source_id": "send_email",
        "summary": "The email send requires user approval before continuing.",
    }

    response = await checkpoint_goal(
        outcome="ask_user",
        summary="The email is drafted and needs approval.",
        status_message="Waiting for approval to send the drafted email.",
        attention_marker_kind="needs_approval",
        evidence=[evidence],
        criterion_updates=[
            {
                "criterion_id": "gcrit_1",
                "status": "in_progress",
                "note": "Drafted; send approval is still pending.",
                "evidence": [evidence],
                "metadata": {"phase": "approval"},
            }
        ],
        **_runtime_kwargs(),
    )

    record_checkpoint.assert_awaited_once()
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.outcome == "ask_user"
    assert checkpoint.evidence[0].source_type == "tool_result"
    assert checkpoint.criterion_updates[0].criterion_id == "gcrit_1"
    assert checkpoint.criterion_updates[0].metadata == {"phase": "approval"}
    assert response["status"] == "waiting"


def test_checkpoint_goal_schema_states_attention_marker_applies_only_to_ask_user() -> None:
    """Fails when the provider-facing attention_marker_kind property stops stating the outcome it needs."""
    parameters = checkpoint_goal.get().get_tool_definition()["function"]["parameters"]

    assert parameters["properties"]["attention_marker_kind"] == {
        "enum": ["needs_approval", "needs_reply", "needs_review"],
        "type": ["string", "null"],
        "default": None,
        "description": "Only valid when outcome is 'ask_user'; otherwise omit it or pass null.",
    }


def test_checkpoint_goal_rejects_attention_marker_outside_ask_user_at_the_tool_boundary() -> None:
    """Fails when a non-ask_user checkpoint carrying attention_marker_kind gets past argument validation.

    Before AppliesWhen the rule lived only in GoalCheckpoint, after the active-goal lookup, so mocked
    eval-environment tools (which never run the tool body) accepted it.
    """
    arguments = {
        "outcome": "block",
        "status_message": "Blocked on CRM access.",
        "attention_marker_kind": "needs_approval",
    }

    with pytest.raises(ToolValidationError) as exc_info:
        checkpoint_goal.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]


async def test_complete_goal_accepts_nested_json_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_goal_feature(monkeypatch)
    updated = _snapshot("completed").model_copy(
        update={"goal": _snapshot("completed").goal.model_copy(update={"version": 4})}
    )
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("blocked")))
    monkeypatch.setattr(lifecycle.GoalService, "list_continuations", AsyncMock(return_value=[]))
    record_checkpoint = AsyncMock(return_value=updated)
    monkeypatch.setattr(lifecycle.GoalService, "record_checkpoint", record_checkpoint)
    evidence = {
        "source_type": "conversation_part",
        "source_id": "msg_1",
        "summary": "Justin replied and the user said no follow-up is needed.",
    }

    response = await complete_goal(
        summary="Justin replied, and no follow-up is needed.",
        evidence=[evidence],
        criterion_updates=[
            {
                "criterion_id": "gcrit_1",
                "status": "satisfied",
                "evidence": [evidence],
            }
        ],
        **_runtime_kwargs(),
    )

    record_checkpoint.assert_awaited_once()
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.outcome == "complete"
    assert checkpoint.evidence[0].source_id == "msg_1"
    assert checkpoint.criterion_updates[0].criterion_id == "gcrit_1"
    assert checkpoint.criterion_updates[0].evidence[0].summary == evidence["summary"]
    assert response["status"] == "completed"


@pytest.mark.parametrize("tool_name", ["complete_goal", "checkpoint_goal"])
async def test_completion_tools_surface_zero_criteria_as_non_retryable_validation_error(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
) -> None:
    _enable_goal_feature(monkeypatch)
    record_checkpoint = AsyncMock(side_effect=GoalContractError("define criteria with update_goal_criteria"))
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("in_progress")))
    monkeypatch.setattr(lifecycle.GoalService, "record_checkpoint", record_checkpoint)
    evidence = [
        {
            "source_type": "conversation_part",
            "source_id": "msg_1",
            "summary": "The assistant reported the objective complete.",
        }
    ]

    with pytest.raises(ToolError, match="update_goal_criteria") as exc_info:
        if tool_name == "complete_goal":
            await complete_goal(summary="The objective appears complete.", evidence=evidence, **_runtime_kwargs())
        else:
            await checkpoint_goal(
                outcome="complete",
                summary="The objective appears complete.",
                evidence=evidence,
                **_runtime_kwargs(),
            )

    assert exc_info.value.error_type == "VALIDATION_ERROR"
    assert exc_info.value.is_retryable is False
    assert record_checkpoint.await_args.args[1].outcome == "complete"


async def test_complete_goal_rejects_malformed_nested_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_goal_feature(monkeypatch)
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("in_progress")))
    monkeypatch.setattr(lifecycle.GoalService, "list_continuations", AsyncMock(return_value=[]))
    record_checkpoint = AsyncMock()
    monkeypatch.setattr(lifecycle.GoalService, "record_checkpoint", record_checkpoint)

    with pytest.raises(ToolError, match="source_id"):
        await complete_goal(
            summary="Justin replied.",
            evidence=[{"source_type": "conversation_part", "summary": "Missing source id."}],
            **_runtime_kwargs(),
        )

    record_checkpoint.assert_not_awaited()
