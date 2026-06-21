from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from framework.goals.models import GoalContinuationData, GoalRunData, GoalSnapshot
from framework.services.goal_continuation_workflow import GoalContinuationWorkflow, GoalContinuationWorkflowResult
from tools.goals import continuations
from tools.goals.continuations import list_goal_continuation_workflows, request_goal_continuation

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 20, 12, 0, 0)


def _snapshot(status: str = "in_progress") -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book a meeting with Contact A",
            status=status,
            version=4,
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _waiting_snapshot() -> GoalSnapshot:
    snapshot = _snapshot("waiting")
    return snapshot.model_copy(update={"goal": snapshot.goal.model_copy(update={"version": 5})})


def _continuation(**overrides: Any) -> GoalContinuationData:
    data: dict[str, Any] = {
        "id": "gcont_1",
        "goal_id": "goal_1",
        "conversation_id": "conv_1",
        "goal_version": 4,
        "status": "active",
        "summary": "Waiting for Contact A to reply",
        "workflow_id": "journey_1",
        "workflow_run_id": "inst_1",
        "expected_event": {"eventType": "email_received"},
        "idempotency_key": "goal_continuation:abc",
        "extra_metadata": {"contactId": "contact_1"},
        "created_at": _now(),
        "updated_at": _now(),
    }
    data.update(overrides)
    return GoalContinuationData(**data)


def _workflow(**overrides: Any) -> GoalContinuationWorkflow:
    data: dict[str, Any] = {
        "key": "wait_for_contact_reply",
        "workflow_id": "journey_1",
        "name": "Wait for contact reply",
        "description": "Waits until the contact replies, then asks AgentFlow to continue the goal.",
        "object_type": "contacts",
        "workflow_type": "DETERMINISTIC",
        "requires_object_id": True,
        "expected_event": {"eventType": "email_received"},
    }
    data.update(overrides)
    return GoalContinuationWorkflow(**data)


async def test_list_goal_continuation_workflows_returns_readable_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_workflows = AsyncMock(return_value=[_workflow()])
    monkeypatch.setattr(continuations, "list_goal_continuation_workflows_via_api", list_workflows)

    response = await list_goal_continuation_workflows()

    list_workflows.assert_awaited_once_with()
    assert response == {
        "count": 1,
        "continuation_options": [
            {
                "continuation_key": "wait_for_contact_reply",
                "name": "Wait for contact reply",
                "description": "Waits until the contact replies, then asks AgentFlow to continue the goal.",
                "object_type": "contacts",
                "requires_object_id": True,
                "expected_event": {"eventType": "email_received"},
            }
        ],
    }


async def test_request_goal_continuation_tool_uses_current_active_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_active_goal = AsyncMock(return_value=_snapshot())
    request_workflow = AsyncMock(
        return_value=GoalContinuationWorkflowResult(
            continuation=_continuation(),
            workflow_entry={"entered": True, "reason": "entry_success", "instanceUuid": "inst_1"},
            snapshot=_waiting_snapshot(),
        )
    )
    monkeypatch.setattr(continuations.GoalService, "get_active_goal", get_active_goal)
    monkeypatch.setattr(continuations, "resolve_goal_continuation_workflow", AsyncMock(return_value=_workflow()))
    monkeypatch.setattr(continuations, "request_goal_continuation_workflow", request_workflow)

    response = await request_goal_continuation(
        continuation_key="wait_for_contact_reply",
        summary="Waiting for Contact A to reply",
        object_id="contact_1",
        metadata={"contactId": "contact_1"},
        conversation_id="conv_1",
        user_id="auth0|user_1",
        call_id="tool_call_1",
    )

    get_active_goal.assert_awaited_once_with("conv_1")
    request_workflow.assert_awaited_once()
    payload = request_workflow.await_args.args[0]
    assert payload.goal_id == "goal_1"
    assert payload.workflow_id == "journey_1"
    assert payload.summary == "Waiting for Contact A to reply"
    assert payload.expected_event == {"eventType": "email_received"}
    assert payload.metadata == {"contactId": "contact_1", "continuationKey": "wait_for_contact_reply"}
    assert payload.idempotency_key.startswith("goal_continuation:")
    assert request_workflow.await_args.kwargs == {"user_id": "auth0|user_1", "object_id": "contact_1"}
    assert response == {
        "status": "requested",
        "goal_id": "goal_1",
        "goal_version": 5,
        "continuation_id": "gcont_1",
        "continuation_key": "wait_for_contact_reply",
        "summary": "Waiting for Contact A to reply",
    }


async def test_request_goal_continuation_tool_idempotency_survives_wait_checkpoint_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_snapshot = _snapshot()
    second_snapshot = _snapshot("waiting").model_copy(
        update={"goal": first_snapshot.goal.model_copy(update={"status": "waiting", "version": 5})}
    )
    request_workflow = AsyncMock(
        return_value=GoalContinuationWorkflowResult(
            continuation=_continuation(),
            workflow_entry={"entered": True, "reason": "entry_success", "instanceUuid": "inst_1"},
            snapshot=_waiting_snapshot(),
        )
    )
    monkeypatch.setattr(
        continuations.GoalService,
        "get_active_goal",
        AsyncMock(side_effect=[first_snapshot, second_snapshot]),
    )
    monkeypatch.setattr(continuations, "resolve_goal_continuation_workflow", AsyncMock(return_value=_workflow()))
    monkeypatch.setattr(continuations, "request_goal_continuation_workflow", request_workflow)

    for _ in range(2):
        await request_goal_continuation(
            continuation_key="wait_for_contact_reply",
            summary="Waiting for Contact A to reply",
            object_id="contact_1",
            conversation_id="conv_1",
            user_id="auth0|user_1",
            call_id="tool_call_1",
        )

    first_payload = request_workflow.await_args_list[0].args[0]
    second_payload = request_workflow.await_args_list[1].args[0]
    assert first_payload.idempotency_key == second_payload.idempotency_key


async def test_request_goal_continuation_tool_requires_object_id_for_object_backed_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(continuations.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(
        continuations,
        "resolve_goal_continuation_workflow",
        AsyncMock(return_value=_workflow()),
    )
    request_workflow = AsyncMock()
    monkeypatch.setattr(continuations, "request_goal_continuation_workflow", request_workflow)

    with pytest.raises(ToolError, match="object_id is required for continuation_key 'wait_for_contact_reply'"):
        await request_goal_continuation(
            continuation_key="wait_for_contact_reply",
            summary="Waiting for Contact A to reply",
            conversation_id="conv_1",
            user_id="auth0|user_1",
            call_id="tool_call_1",
        )

    request_workflow.assert_not_awaited()


async def test_request_goal_continuation_tool_requires_active_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(continuations.GoalService, "get_active_goal", AsyncMock(return_value=None))
    request_workflow = AsyncMock()
    monkeypatch.setattr(continuations, "request_goal_continuation_workflow", request_workflow)

    with pytest.raises(ToolError, match="requires an active goal"):
        await request_goal_continuation(
            continuation_key="wait_for_contact_reply",
            summary="Waiting for Contact A to reply",
            conversation_id="conv_1",
            user_id="auth0|user_1",
            call_id="tool_call_1",
        )

    request_workflow.assert_not_awaited()


async def test_request_goal_continuation_tool_rejects_blocked_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(continuations.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("blocked")))
    request_workflow = AsyncMock()
    monkeypatch.setattr(continuations, "request_goal_continuation_workflow", request_workflow)

    with pytest.raises(ToolError, match="active goal is 'blocked'"):
        await request_goal_continuation(
            continuation_key="wait_for_contact_reply",
            summary="Waiting for Contact A to reply",
            conversation_id="conv_1",
            user_id="auth0|user_1",
            call_id="tool_call_1",
        )

    request_workflow.assert_not_awaited()


async def test_request_goal_continuation_tool_requires_runtime_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_active_goal = AsyncMock()
    monkeypatch.setattr(continuations.GoalService, "get_active_goal", get_active_goal)

    with pytest.raises(ToolError, match="conversation_id is required"):
        await request_goal_continuation(
            continuation_key="wait_for_contact_reply",
            summary="Waiting for Contact A to reply",
            user_id="auth0|user_1",
            call_id="tool_call_1",
        )

    get_active_goal.assert_not_awaited()


def test_request_goal_continuation_tool_requires_approval() -> None:
    assert request_goal_continuation.get().name == "request_goal_continuation"
    assert request_goal_continuation.get().requires_approval() is True
    assert request_goal_continuation.get().runtime_visibility == "goal_mode"
    assert list_goal_continuation_workflows.get().runtime_visibility == "goal_mode"
    assert list_goal_continuation_workflows.get().name == "list_goal_continuation_options"
    assert list_goal_continuation_workflows.get().requires_approval() is False
