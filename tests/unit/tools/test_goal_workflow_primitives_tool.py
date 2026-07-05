from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest

from framework.exceptions import ToolError, ToolValidationError
from framework.goals.models import GoalContinuationData, GoalRunData, GoalSnapshot
from framework.services.goal_workflow_primitives import GoalWorkflowPrimitiveResult
from tools.goals import primitives
from tools.goals.primitives import WaitBranchInput, delay, wait_for_any, wait_until

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 26, 12, 0, 0)


def _snapshot(status: str = "in_progress") -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Get Justin to accept the meeting",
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
        "summary": "Waiting for Justin to accept the meeting",
        "workflow_id": "journey_1",
        "workflow_run_id": "inst_1",
        "expected_event": {},
        "idempotency_key": "goal_runtime:abc",
        "extra_metadata": {},
        "created_at": _now(),
        "updated_at": _now(),
    }
    data.update(overrides)
    return GoalContinuationData(**data)


def _result(summary: str = "Waiting for Justin to accept the meeting") -> GoalWorkflowPrimitiveResult:
    return GoalWorkflowPrimitiveResult(
        continuation=_continuation(summary=summary),
        workflow_entry={
            "entered": True,
            "reason": "entry_success",
            "instanceUuid": "inst_1",
            "journeyUuid": "journey_1",
        },
        snapshot=_waiting_snapshot(),
    )


def _runtime_kwargs() -> dict[str, str]:
    return {"conversation_id": "conv_1", "user_id": "auth0|user_1", "call_id": "tool_call_1"}


def test_wait_until_rejects_unknown_duration_argument_name() -> None:
    with pytest.raises(ToolValidationError) as exc_info:
        wait_until.get().validate_parameters(
            {"purpose": "Pause until later", "wait_type": "timer", "durration_value": 5}
        )

    message = exc_info.value.message
    assert "Unknown parameter 'durration_value'" in message
    assert "duration_value" in message
    assert "duration_unit" in message
    assert "purpose" in message
    assert "wait_type" in message


async def test_delay_tool_requests_generated_delay_primitive(monkeypatch: pytest.MonkeyPatch) -> None:
    get_active_goal = AsyncMock(return_value=_snapshot())
    request_primitive = AsyncMock(return_value=_result("Pause until tomorrow morning"))
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", get_active_goal)
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    response = await delay(
        purpose="Pause until tomorrow morning",
        duration_value=1,
        duration_unit="days",
        metadata={"reason": "calendar acceptance can arrive later"},
        **_runtime_kwargs(),
    )

    get_active_goal.assert_awaited_once_with("conv_1")
    request_primitive.assert_awaited_once()
    payload = request_primitive.await_args.args[0]
    assert payload.goal_id == "goal_1"
    assert payload.workflow_id is None
    assert payload.summary == "Pause until tomorrow morning"
    assert payload.wait_kind == "delay"
    assert payload.expected_fire_at is not None
    assert payload.health_check_at is not None
    assert payload.health_check_at == payload.expected_fire_at + timedelta(seconds=300)
    assert payload.idempotency_key.startswith("goal_runtime:delay:")
    assert payload.metadata["conversationId"] == "conv_1"
    assert payload.metadata["primitive"] == "delay"
    assert payload.metadata["reason"] == "calendar acceptance can arrive later"
    assert payload.metadata["expectedFireAt"] == payload.expected_fire_at.isoformat()
    assert payload.metadata["healthCheckAt"] == payload.health_check_at.isoformat()
    assert request_primitive.await_args.kwargs == {
        "primitive": "delay",
        "config": {"durationMs": 86_400_000},
        "user_id": "auth0|user_1",
        "object_type": None,
        "object_id": None,
    }
    assert response["status"] == "waiting"
    assert response["primitive"] == "delay"
    assert response["goal_version"] == 5
    assert response["wait_summary"] == "Pause until tomorrow morning"
    assert "continuation_id" not in response
    assert "workflow_id" not in response
    assert "workflow_run_id" not in response


async def test_wait_until_property_change_requires_object_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="object_type and object_id are required"):
        await wait_until(
            purpose="Wait until the meeting is accepted",
            wait_type="property_change",
            property_filter={"filters": [{"field": "status", "operator": "equals", "value": "accepted"}]},
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_until_event_maps_semantic_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("blocked")))
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    await wait_until(
        purpose="Waiting for Justin to accept the meeting",
        wait_type="event",
        source="calendar",
        event_type="event_updated",
        event_filter={"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
        metadata={"meetingId": "meeting_1"},
        **_runtime_kwargs(),
    )

    payload = request_primitive.await_args.args[0]
    assert payload.wait_kind == "wait_until"
    assert payload.expected_fire_at is None
    assert payload.health_check_at is not None
    assert payload.expected_event == {"waitType": "event", "source": "calendar", "eventType": "event_updated"}
    assert payload.metadata["primitive"] == "wait_until"
    assert request_primitive.await_args.kwargs == {
        "primitive": "wait_until",
        "config": {
            "waitType": "event",
            "source": "calendar",
            "eventType": "event_updated",
            "eventFilter": {"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
        },
        "user_id": "auth0|user_1",
        "object_type": None,
        "object_id": None,
    }


async def test_wait_until_event_requires_event_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="event_filter must be a non-empty JSON object"):
        await wait_until(
            purpose="Waiting for a calendar event update",
            wait_type="event",
            source="calendar",
            event_type="event_updated",
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_until_timer_rejects_object_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="object_type and object_id are only supported for property_change waits"):
        await wait_until(
            purpose="Wait for a short timer",
            wait_type="timer",
            duration_value=5,
            duration_unit="minutes",
            object_type="contact",
            object_id="contact_1",
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_until_date_requires_future_rfc3339_datetime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="target_date must be an RFC3339 datetime with timezone"):
        await wait_until(
            purpose="Wait until tomorrow",
            wait_type="date",
            target_date="tomorrow",
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


def test_wait_until_schema_documents_mode_requirements() -> None:
    schema = wait_until.get().get_tool_definition()["function"]["parameters"]
    properties = schema["properties"]
    public_params = {
        "purpose",
        "wait_type",
        "duration_value",
        "duration_unit",
        "target_date",
        "property_filter",
        "source",
        "event_type",
        "event_filter",
        "object_type",
        "object_id",
        "timeout_value",
        "timeout_unit",
        "metadata",
    }

    assert public_params <= set(properties)
    for param_name in public_params:
        description = properties[param_name].get("description", "")
        assert description
        assert not description.startswith("Parameter ")

    assert "Required only for timer waits" in properties["duration_value"]["description"]
    assert "2026-07-10T09:00:00-04:00" in properties["target_date"]["description"]
    assert "Required and non-empty only for property_change waits" in properties["property_filter"]["description"]
    assert "slack" in properties["source"]["description"]
    assert "email_received" in properties["event_type"]["description"]
    assert "Required and non-empty only for event waits" in properties["event_filter"]["description"]
    assert "Required only for property_change waits" in properties["object_type"]["description"]
    assert "Required only for property_change waits" in properties["object_id"]["description"]
    assert "Optional only for property_change waits" in properties["timeout_value"]["description"]
    assert "Optional only for property_change waits" in properties["timeout_unit"]["description"]


def test_wait_for_any_branch_schema_documents_mode_requirements() -> None:
    schema = wait_for_any.get().get_tool_definition()["function"]["parameters"]
    branch_schema = schema["properties"]["branches"]["items"]
    branch_properties = branch_schema["properties"]

    for param_name, param_schema in branch_properties.items():
        description = param_schema.get("description", "")
        assert description, param_name
        assert not description.startswith("Parameter ")

    assert "Each mode has its own required fields" in branch_properties["wait_type"]["description"]
    assert "Required only when wait_type is timer" in branch_properties["duration_value"]["description"]
    assert "2026-07-10T09:00:00-04:00" in branch_properties["target_date"]["description"]
    assert (
        "Required and non-empty only when wait_type is property_change"
        in branch_properties["property_filter"]["description"]
    )
    assert "slack" in branch_properties["source"]["description"]
    assert "email_received" in branch_properties["event_type"]["description"]
    assert "Required and non-empty only when wait_type is event" in branch_properties["event_filter"]["description"]


async def test_wait_for_any_rejects_raw_routing_keys_in_branch_schema() -> None:
    with pytest.raises(ValidationError):
        WaitBranchInput(
            id="reply",
            wait_type="timer",
            duration_value=5,
            duration_unit="minutes",
            to="raw_node_key",
        )


async def test_wait_for_any_maps_branches_without_workflow_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    await wait_for_any(
        purpose="Wait for either acceptance or a timeout",
        branches=[
            WaitBranchInput(
                id="accepted",
                label="Accepted",
                wait_type="event",
                source="calendar",
                event_type="event_updated",
                event_filter={"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
            ),
            WaitBranchInput(id="timeout", wait_type="timer", duration_value=2, duration_unit="hours"),
        ],
        metadata={"meetingId": "meeting_1"},
        **_runtime_kwargs(),
    )

    payload = request_primitive.await_args.args[0]
    assert payload.expected_event == {
        "waitType": "race",
        "branches": [
            {"id": "accepted", "waitType": "event"},
            {"id": "timeout", "waitType": "timer"},
        ],
    }
    config = request_primitive.await_args.kwargs["config"]
    assert config == {
        "branches": [
            {
                "id": "accepted",
                "label": "Accepted",
                "waitType": "event",
                "source": "calendar",
                "eventType": "event_updated",
                "eventFilter": {"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
            },
            {
                "id": "timeout",
                "label": "timeout",
                "waitType": "timer",
                "durationValue": 2,
                "durationUnit": "hours",
            },
        ]
    }
    assert all("to" not in branch for branch in config["branches"])


def test_goal_runtime_primitive_tools_are_goal_mode_visible() -> None:
    for tool_func in (delay, wait_until, wait_for_any):
        tool_instance = tool_func.get()
        assert tool_instance.runtime_visibility == "goal_mode"
        assert tool_instance.approval_config is None
