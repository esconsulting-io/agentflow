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
from tools.goals.primitives import WaitBranchInput, delay, list_goal_wait_events, wait_for_any, wait_until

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


@pytest.fixture(autouse=True)
def _goal_wait_event_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        primitives,
        "execute_graphql",
        AsyncMock(
            return_value={
                "journeyEventCatalog": {
                    "sources": [
                        {
                            "id": "calendar",
                            "label": "Calendar",
                            "events": [
                                {
                                    "source": "calendar",
                                    "eventType": "event_updated",
                                    "label": "Event updated",
                                    "description": "When a calendar event is updated",
                                    "supportedSurfaces": ["wait_until", "wait_for_any"],
                                    "objectTypes": ["events"],
                                    "waitFilterFields": [{"id": "objectId", "name": "objectId"}],
                                    "defaultWaitFilter": None,
                                }
                            ],
                        },
                        {
                            "id": "mail",
                            "label": "Mail",
                            "events": [
                                {
                                    "source": "mail",
                                    "eventType": "email_received",
                                    "label": "Email received",
                                    "description": "When an email is received",
                                    "supportedSurfaces": ["wait_until", "wait_for_any"],
                                    "objectTypes": ["emails"],
                                    "waitFilterFields": [
                                        {"id": "threadId", "name": "threadId"},
                                        {"id": "subject", "name": "subject"},
                                        {"id": "provider", "name": "provider"},
                                        {"id": "userId", "name": "userId"},
                                        {
                                            "id": "direction",
                                            "name": "direction",
                                            "allowedValues": ["INBOUND", "OUTBOUND"],
                                        },
                                    ],
                                    "defaultWaitFilter": None,
                                }
                            ],
                        },
                    ]
                }
            }
        ),
    )


async def test_list_goal_wait_events_returns_api_owned_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    execute_graphql = AsyncMock(
        return_value={
            "journeyEventCatalog": {
                "sources": [
                    {
                        "id": "mail",
                        "label": "Mail",
                        "events": [
                            {
                                "source": "mail",
                                "eventType": "email_received",
                                "label": "Email received",
                                "description": "When an email is received",
                                "supportedSurfaces": ["entry_trigger", "wait_until", "wait_for_any"],
                                "objectTypes": ["emails"],
                                "waitFilterFields": [{"id": "threadId", "name": "threadId"}],
                                "defaultWaitFilter": {
                                    "filterGroups": [
                                        {
                                            "filters": [
                                                {
                                                    "field": "threadId",
                                                    "operator": "eq",
                                                    "value": "{{primary_object.properties.threadId}}",
                                                }
                                            ]
                                        }
                                    ]
                                },
                            }
                        ],
                    }
                ]
            }
        }
    )
    monkeypatch.setattr(primitives, "execute_graphql", execute_graphql)

    result = await list_goal_wait_events(**_runtime_kwargs())

    execute_graphql.assert_awaited_once_with(
        "GoalWaitEventCatalog",
        primitives.GOAL_WAIT_EVENT_CATALOG_QUERY,
        tool_name="list_goal_wait_events",
        prefer_internal_auth=True,
    )
    assert result["event_ids"] == ["mail.email_received"]
    mail_event = result["sources"][0]["events"][0]
    assert mail_event["event_id"] == "mail.email_received"
    assert mail_event["event_type"] == "email_received"
    assert mail_event["default_wait_filter"]["filterGroups"][0]["filters"][0]["field"] == "threadId"
    assert mail_event["event_filter_shape"] == {
        "filters": [{"field": "<wait_filter_fields.id>", "operator": "eq", "value": "<value>"}]
    }
    assert "Copy event_id and wait_filter_fields.id exactly" in result["event_filter_contract"]
    assert "meeting_id" in result["event_filter_contract"]


async def test_list_goal_wait_events_filters_to_exact_event(monkeypatch: pytest.MonkeyPatch) -> None:
    execute_graphql = AsyncMock(
        return_value={
            "journeyEventCatalog": {
                "sources": [
                    {
                        "id": "mail",
                        "label": "Mail",
                        "events": [
                            {
                                "source": "mail",
                                "eventType": "email_received",
                                "label": "Email received",
                                "description": "When an email is received",
                                "supportedSurfaces": ["wait_until", "wait_for_any"],
                                "objectTypes": ["emails"],
                                "waitFilterFields": [
                                    {"id": "threadId", "name": "threadId"},
                                    {"id": "direction", "name": "direction", "allowedValues": ["INBOUND", "OUTBOUND"]},
                                ],
                                "defaultWaitFilter": None,
                            },
                            {
                                "source": "mail",
                                "eventType": "email_sent",
                                "label": "Email sent",
                                "description": "When an email is sent",
                                "supportedSurfaces": ["wait_until", "wait_for_any"],
                                "objectTypes": ["emails"],
                                "waitFilterFields": [{"id": "messageId", "name": "messageId"}],
                                "defaultWaitFilter": None,
                            },
                        ],
                    }
                ]
            }
        }
    )
    monkeypatch.setattr(primitives, "execute_graphql", execute_graphql)

    result = await list_goal_wait_events(event_id="mail.email_received", **_runtime_kwargs())

    assert result["filtered_by"] == {"event_id": "mail.email_received"}
    assert result["event"]["event_id"] == "mail.email_received"
    assert result["event"]["event_type"] == "email_received"
    assert [event["event_type"] for event in result["sources"][0]["events"]] == ["email_received"]


async def test_list_goal_wait_events_rejects_malformed_event_id() -> None:
    with pytest.raises(ToolError, match="event_id must be an exact catalog event id"):
        await list_goal_wait_events(event_id="calendar.calendar.event_updated", **_runtime_kwargs())


async def test_goal_event_wait_tools_reject_split_event_fields() -> None:
    with pytest.raises(ToolError, match="event_type, source are not supported"):
        await list_goal_wait_events(source="mail", event_type="email_received", **_runtime_kwargs())

    with pytest.raises(ToolError, match="event_type, source are not supported"):
        await wait_until(
            purpose="Waiting for a reply",
            wait_type="event",
            source="mail",
            event_type="email_received",
            event_filter={"filters": [{"field": "threadId", "operator": "eq", "value": "thread_1"}]},
            **_runtime_kwargs(),
        )


@pytest.fixture(autouse=True)
def _no_active_continuations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "list_continuations", AsyncMock(return_value=[]))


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
    }
    assert response["status"] == "waiting"
    assert response["primitive"] == "delay"
    assert response["goal_version"] == 5
    assert response["wait_summary"] == "Pause until tomorrow morning"
    assert "continuation_id" not in response
    assert "workflow_id" not in response
    assert "workflow_run_id" not in response


async def test_wait_until_rejects_property_change_wait_type(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="wait_type must be one of timer, date, event"):
        await wait_until(
            purpose="Wait until the meeting is accepted",
            wait_type="property_change",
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
        event_id="calendar.event_updated",
        event_filter={"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
        metadata={"meetingId": "meeting_1"},
        **_runtime_kwargs(),
    )

    payload = request_primitive.await_args.args[0]
    assert payload.wait_kind == "wait_for_any"
    assert payload.expected_fire_at is not None
    assert payload.health_check_at is not None
    assert payload.expected_event == {
        "waitType": "race",
        "branches": [
            {"id": "condition_met", "waitType": "event"},
            {"id": "check_in", "waitType": "timer"},
        ],
    }
    assert payload.metadata["primitive"] == "wait_until"
    assert payload.metadata["autoCheckIn"] is True
    assert payload.metadata["autoCheckInSeconds"] == primitives.GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS
    assert payload.metadata["waitSignature"]["config"] == request_primitive.await_args.kwargs["config"]
    assert request_primitive.await_args.kwargs == {
        "primitive": "wait_for_any",
        "config": {
            "branches": [
                {
                    "id": "condition_met",
                    "label": "Condition met",
                    "waitType": "event",
                    "source": "calendar",
                    "eventType": "event_updated",
                    "eventFilter": {"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
                },
                {
                    "id": "check_in",
                    "label": "Check in and reassess",
                    "waitType": "timer",
                    "durationValue": primitives.GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS,
                    "durationUnit": "seconds",
                },
            ]
        },
        "user_id": "auth0|user_1",
    }


async def test_wait_until_rejects_duplicate_active_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    request_primitive = AsyncMock()
    existing_signature = {
        "config": {
            "branches": [
                {
                    "id": "condition_met",
                    "label": "Condition met",
                    "waitType": "event",
                    "source": "calendar",
                    "eventType": "event_updated",
                    "eventFilter": {"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
                },
                {
                    "id": "check_in",
                    "label": "Check in and reassess",
                    "waitType": "timer",
                    "durationValue": primitives.GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS,
                    "durationUnit": "seconds",
                },
            ]
        }
    }
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("waiting")))
    monkeypatch.setattr(
        primitives.GoalService,
        "list_continuations",
        AsyncMock(return_value=[_continuation(extra_metadata={"waitSignature": existing_signature})]),
    )
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="already owns this wait"):
        await wait_until(
            purpose="Waiting for Justin to accept the meeting",
            wait_type="event",
            event_id="calendar.event_updated",
            event_filter={"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_until_uses_agent_selected_check_in_after_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    await wait_until(
        purpose="Wait for the customer to reply before following up",
        wait_type="event",
        event_id="mail.email_received",
        event_filter={"filters": [{"field": "threadId", "operator": "equals", "value": "thread_1"}]},
        check_in_after_seconds=7200,
        **_runtime_kwargs(),
    )

    payload = request_primitive.await_args.args[0]
    assert payload.metadata["primitive"] == "wait_until"
    assert payload.metadata["autoCheckIn"] is True
    assert payload.metadata["autoCheckInSeconds"] == 7200
    assert request_primitive.await_args.kwargs["config"]["branches"][-1]["durationValue"] == 7200


async def test_wait_until_ignores_check_in_for_scheduled_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    response = await wait_until(
        purpose="Wait until tomorrow morning",
        wait_type="timer",
        duration_value=1,
        duration_unit="days",
        check_in_after_seconds=3600,
        **_runtime_kwargs(),
    )

    payload = request_primitive.await_args.args[0]
    assert payload.metadata["ignoredCheckInAfterSeconds"] == 3600
    assert response["notices"] == [
        "check_in_after_seconds ignored because this wait already has a scheduled timer/date fire."
    ]


async def test_wait_until_event_requires_event_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="event_filter must be a non-empty JSON object"):
        await wait_until(
            purpose="Waiting for a calendar event update",
            wait_type="event",
            event_id="calendar.event_updated",
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_until_event_rejects_non_catalog_filter_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="filters/filterGroups"):
        await wait_until(
            purpose="Waiting for a reply",
            wait_type="event",
            event_id="mail.email_received",
            event_filter={"from": "justin@esconsulting.io"},
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_until_event_rejects_fields_missing_from_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="unsupported field.*from"):
        await wait_until(
            purpose="Waiting for a reply",
            wait_type="event",
            event_id="mail.email_received",
            event_filter={"filters": [{"field": "from", "operator": "eq", "value": "justin@esconsulting.io"}]},
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_until_event_rejects_invalid_catalog_field_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="direction.*INBOUND, OUTBOUND.*'inbound'"):
        await wait_until(
            purpose="Waiting for a reply",
            wait_type="event",
            event_id="mail.email_received",
            event_filter={
                "filters": [
                    {"field": "direction", "operator": "eq", "value": "inbound"},
                    {"field": "threadId", "operator": "eq", "value": "thread_1"},
                ]
            },
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_until_rejects_removed_object_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="object_id, object_type are not supported for goal waits"):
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
        "event_id",
        "event_filter",
        "metadata",
    }

    assert public_params <= set(properties)
    assert not {
        "property_filter",
        "source",
        "event_type",
        "object_type",
        "object_id",
        "timeout_value",
        "timeout_unit",
    } & set(properties)
    for param_name in public_params:
        description = properties[param_name].get("description", "")
        assert description
        assert not description.startswith("Parameter ")

    assert "timer, date, or event" in properties["wait_type"]["description"]
    assert "Required only for timer waits" in properties["duration_value"]["description"]
    assert "Required only for timer waits" in properties["duration_unit"]["description"]
    assert "2026-07-10T09:00:00-04:00" in properties["target_date"]["description"]
    assert "calendar.event_updated" in properties["event_id"]["description"]
    assert "do not split it into source/event_type" in properties["event_id"]["description"]
    assert "Required and non-empty only for event waits" in properties["event_filter"]["description"]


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
    assert "calendar.event_updated" in branch_properties["event_id"]["description"]
    assert "source/event_type" in branch_properties["event_id"]["description"]
    assert "property_filter" not in branch_properties
    assert "source" not in branch_properties
    assert "event_type" not in branch_properties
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


async def test_wait_for_any_rejects_property_change_branch_type() -> None:
    with pytest.raises(ValidationError):
        WaitBranchInput(
            id="status_ready",
            wait_type="property_change",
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
                event_id="calendar.event_updated",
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


async def test_wait_for_any_accepts_plain_json_branch_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    await wait_for_any(
        purpose="Wait for either a reply or two minutes",
        branches=[
            {
                "id": "reply_received",
                "label": "Reply received",
                "wait_type": "event",
                "event_id": "mail.email_received",
                "event_filter": {
                    "filters": [{"field": "threadId", "operator": "eq", "value": "thread_1"}],
                },
            },
            {"id": "timeout", "wait_type": "timer", "duration_value": 2, "duration_unit": "minutes"},
        ],
        **_runtime_kwargs(),
    )

    assert request_primitive.await_args.kwargs["config"] == {
        "branches": [
            {
                "id": "reply_received",
                "label": "Reply received",
                "waitType": "event",
                "source": "mail",
                "eventType": "email_received",
                "eventFilter": {"filters": [{"field": "threadId", "operator": "eq", "value": "thread_1"}]},
            },
            {
                "id": "timeout",
                "label": "timeout",
                "waitType": "timer",
                "durationValue": 2,
                "durationUnit": "minutes",
            },
        ]
    }


async def test_wait_for_any_rejects_invalid_catalog_field_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="direction.*INBOUND, OUTBOUND.*'inbound'"):
        await wait_for_any(
            purpose="Wait for either a reply or two minutes",
            branches=[
                {
                    "id": "reply_received",
                    "label": "Reply received",
                    "wait_type": "event",
                    "event_id": "mail.email_received",
                    "event_filter": {
                        "filters": [
                            {"field": "direction", "operator": "eq", "value": "inbound"},
                            {"field": "threadId", "operator": "eq", "value": "thread_1"},
                        ],
                    },
                },
                {"id": "timeout", "wait_type": "timer", "duration_value": 2, "duration_unit": "minutes"},
            ],
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_for_any_ignores_check_in_when_any_branch_has_scheduled_fire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    response = await wait_for_any(
        purpose="Wait for either acceptance or a timeout",
        branches=[
            WaitBranchInput(
                id="accepted",
                wait_type="event",
                event_id="calendar.event_updated",
                event_filter={"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
            ),
            WaitBranchInput(id="timeout", wait_type="timer", duration_value=2, duration_unit="hours"),
        ],
        check_in_after_seconds=3600,
        **_runtime_kwargs(),
    )

    payload = request_primitive.await_args.args[0]
    assert payload.metadata["ignoredCheckInAfterSeconds"] == 3600
    assert response["notices"] == [
        "check_in_after_seconds ignored because wait_for_any already has a scheduled timer/date branch."
    ]


async def test_wait_for_any_adds_check_in_branch_for_pure_external_races(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    await wait_for_any(
        purpose="Wait for either a reply or a calendar acceptance",
        branches=[
            WaitBranchInput(
                id="reply_received",
                label="Reply received",
                wait_type="event",
                event_id="mail.email_received",
                event_filter={"filters": [{"field": "threadId", "operator": "equals", "value": "thread_1"}]},
            ),
            WaitBranchInput(
                id="accepted",
                label="Accepted",
                wait_type="event",
                event_id="calendar.event_updated",
                event_filter={"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
            ),
        ],
        metadata={"meetingId": "meeting_1"},
        **_runtime_kwargs(),
    )

    payload = request_primitive.await_args.args[0]
    assert payload.expected_fire_at is not None
    assert payload.metadata["autoCheckIn"] is True
    assert payload.metadata["autoCheckInSeconds"] == primitives.GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS
    assert payload.expected_event == {
        "waitType": "race",
        "branches": [
            {"id": "reply_received", "waitType": "event"},
            {"id": "accepted", "waitType": "event"},
            {"id": "check_in", "waitType": "timer"},
        ],
    }
    config = request_primitive.await_args.kwargs["config"]
    assert config["branches"][-1] == {
        "id": "check_in",
        "label": "Check in and reassess",
        "waitType": "timer",
        "durationValue": primitives.GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS,
        "durationUnit": "seconds",
    }


async def test_wait_for_any_allows_eight_external_branches_plus_internal_check_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    await wait_for_any(
        purpose="Wait for any customer stakeholder to reply",
        branches=[
            WaitBranchInput(
                id=f"reply_{index}",
                label=f"Reply {index}",
                wait_type="event",
                event_id="mail.email_received",
                event_filter={"filters": [{"field": "subject", "operator": "equals", "value": f"Subject {index}"}]},
            )
            for index in range(1, 9)
        ],
        **_runtime_kwargs(),
    )

    config = request_primitive.await_args.kwargs["config"]
    assert len(config["branches"]) == 9
    assert config["branches"][-1]["id"] == "check_in"
    assert len(request_primitive.await_args.args[0].expected_event["branches"]) == 9


def test_goal_runtime_wait_tools_are_available_for_start_goal_turns() -> None:
    for tool_func in (delay, list_goal_wait_events, wait_until, wait_for_any):
        tool_instance = tool_func.get()
        assert tool_instance.runtime_visibility == "always"
        assert tool_instance.approval_config is None


def test_goal_event_wait_tools_expose_event_id_not_split_event_fields() -> None:
    list_schema = list_goal_wait_events.get().input_schema_openai["properties"]
    wait_schema = wait_until.get().input_schema_openai["properties"]

    assert "event_id" in list_schema
    assert "event_id" in wait_schema
    assert "event_id" in WaitBranchInput.model_fields
    assert "source" not in list_schema
    assert "source" not in wait_schema
    assert "source" not in WaitBranchInput.model_fields
    assert "event_type" not in list_schema
    assert "event_type" not in wait_schema
    assert "event_type" not in WaitBranchInput.model_fields
