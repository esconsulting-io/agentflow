from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
from typing import Any
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest

from framework.evals.context import fixture_scope
from framework.evals.graphql_bridge import maybe_serve_fixture_graphql
from framework.exceptions import ToolError, ToolValidationError
from framework.extensions.workflow_events import (
    WorkflowEventWaitCancellation,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
    workflow_event_provider_registry,
)
from framework.goals.models import GoalContinuationData, GoalRunData, GoalSnapshot
from framework.services import workflow_event_catalog_api_client
from framework.services.goal_workflow_primitives import GoalWorkflowPrimitiveResult
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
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
        snapshot=_waiting_snapshot(),
    )


def _wait_for_any_signature(*, object_id: str) -> dict[str, Any]:
    return {
        "config": {
            "branches": [
                {
                    "id": "original_acceptance_id",
                    "label": "Original acceptance label",
                    "waitType": "event",
                    "source": "calendar",
                    "eventType": "event_updated",
                    "eventFilter": {"filters": [{"field": "objectId", "operator": "equals", "value": object_id}]},
                },
                {
                    "id": "original_timeout_id",
                    "label": "Original timeout label",
                    "waitType": "timer",
                    "durationValue": 2,
                    "durationUnit": "hours",
                },
            ]
        }
    }


def _runtime_kwargs() -> dict[str, ToolRuntimeContext]:
    return {
        "runtime": build_tool_runtime_context(
            call_id="tool_call_1",
            conversation_id="conv_1",
            user_id="auth0|user_1",
        )
    }


@pytest.fixture(autouse=True)
def _goal_wait_event_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives, "_wait_event_catalog_cache", None, raising=False)
    monkeypatch.setattr(primitives, "_wait_event_catalog_lock", asyncio.Lock(), raising=False)
    monkeypatch.setattr(
        primitives,
        "fetch_workflow_event_catalog",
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
                                    "waitFilterFields": [
                                        {
                                            "id": "objectId",
                                            "name": "objectId",
                                            "type": "string",
                                            "allowedOperators": ["eq", "equals"],
                                        },
                                        {
                                            "id": "startDateTime",
                                            "name": "startDateTime",
                                            "type": "datetime",
                                            "allowedOperators": ["after", "before", "on"],
                                        },
                                    ],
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
                                        {
                                            "id": "threadId",
                                            "name": "threadId",
                                            "type": "string",
                                            "allowedOperators": ["eq", "equals"],
                                        },
                                        {
                                            "id": "subject",
                                            "name": "subject",
                                            "type": "string",
                                            "allowedOperators": ["eq", "equals"],
                                        },
                                        {
                                            "id": "provider",
                                            "name": "provider",
                                            "type": "string",
                                            "allowedOperators": ["eq", "equals"],
                                        },
                                        {
                                            "id": "userId",
                                            "name": "userId",
                                            "type": "string",
                                            "allowedOperators": ["eq", "equals"],
                                        },
                                        {
                                            "id": "direction",
                                            "name": "direction",
                                            "type": "string",
                                            "allowedOperators": ["eq", "equals"],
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
    fetch_catalog = AsyncMock(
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
                                "waitFilterFields": [
                                    {
                                        "id": "threadId",
                                        "name": "threadId",
                                        "type": "string",
                                        "allowedOperators": ["eq", "equals"],
                                    }
                                ],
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
    monkeypatch.setattr(primitives, "fetch_workflow_event_catalog", fetch_catalog)

    result = await list_goal_wait_events()

    fetch_catalog.assert_awaited_once_with(tool_name="list_goal_wait_events")
    assert result["event_ids"] == ["mail.email_received"]
    mail_event = result["sources"][0]["events"][0]
    assert mail_event["event_id"] == "mail.email_received"
    assert mail_event["event_type"] == "email_received"
    assert mail_event["wait_filter_fields"] == [
        {
            "id": "threadId",
            "name": "threadId",
            "type": "string",
            "allowedOperators": ["eq", "equals"],
        }
    ]
    assert "default_wait_filter" not in mail_event
    assert mail_event["event_filter_shape"] == {
        "filters": [{"field": "<wait_filter_fields.id>", "operator": "eq", "value": "<value>"}]
    }
    assert "Copy event_id and wait_filter_fields.id exactly" in result["event_filter_contract"]
    assert "meeting_id" in result["event_filter_contract"]
    assert "Filter values must be literal" in result["event_filter_contract"]
    assert "operators published for the chosen field" in result["event_filter_contract"]


async def test_list_goal_wait_events_uses_eval_boundary_without_polluting_live_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_response = primitives.fetch_workflow_event_catalog.return_value

    class _Provider:
        def __init__(self) -> None:
            self.live_catalog_calls = 0

        async def fetch_event_catalog(self, *, tool_name: str) -> dict[str, object]:
            fixture_payload = await maybe_serve_fixture_graphql("WorkflowEventCatalog", None, tool_name=tool_name)
            if fixture_payload is not None:
                return fixture_payload
            self.live_catalog_calls += 1
            return live_response

        async def start_external_wait(self, request: WorkflowEventWaitRequest) -> WorkflowEventWaitHandle:
            raise NotImplementedError("catalog tests do not start external waits")

        async def cancel_external_wait(self, request: WorkflowEventWaitCancellation) -> None:
            raise NotImplementedError("catalog tests do not cancel external waits")

    provider = _Provider()
    snapshot = workflow_event_provider_registry.snapshot()
    workflow_event_provider_registry.restore(provider)
    monkeypatch.setattr(
        primitives,
        "fetch_workflow_event_catalog",
        workflow_event_catalog_api_client.fetch_workflow_event_catalog,
    )
    try:
        with fixture_scope("core"):
            fixture_result = await list_goal_wait_events()

        assert fixture_result["event_ids"] == ["mail.email_received"]
        fixture_result["sources"][0]["events"][0]["object_types"].append("polluted")

        live_result = await list_goal_wait_events()

        assert "calendar.event_updated" in live_result["event_ids"]

        with fixture_scope("core"):
            fixture_result_after_live_cache = await list_goal_wait_events()
    finally:
        workflow_event_provider_registry.restore(snapshot)

    assert fixture_result_after_live_cache["event_ids"] == ["mail.email_received"]
    assert fixture_result_after_live_cache["sources"][0]["events"][0]["object_types"] == ["emails"]
    assert provider.live_catalog_calls == 1


async def test_goal_wait_event_catalog_cache_single_flights_and_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_response = primitives.fetch_workflow_event_catalog.return_value
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def _fetch_catalog(*, tool_name: str) -> dict[str, Any]:
        assert tool_name in {"list_goal_wait_events", "wait_until"}
        fetch_started.set()
        await release_fetch.wait()
        return catalog_response

    fetch_catalog = AsyncMock(side_effect=_fetch_catalog)
    clock = [100.0]
    monkeypatch.setattr(primitives, "fetch_workflow_event_catalog", fetch_catalog)
    monkeypatch.setattr(primitives, "monotonic", lambda: clock[0], raising=False)

    config = {
        "waitType": "event",
        "source": "mail",
        "eventType": "email_received",
        "eventFilter": {"filters": [{"field": "threadId", "operator": "eq", "value": "thread_1"}]},
    }
    first = asyncio.create_task(primitives._validate_event_wait_fields(config, tool_name="wait_until"))
    second = asyncio.create_task(primitives._validate_event_wait_fields(config, tool_name="wait_until"))
    await fetch_started.wait()
    assert fetch_catalog.await_count == 1

    release_fetch.set()
    await asyncio.gather(first, second)
    await list_goal_wait_events()
    assert fetch_catalog.await_count == 1

    clock[0] += 61
    await list_goal_wait_events()
    assert fetch_catalog.await_count == 2


@pytest.mark.parametrize(
    ("invalid_field", "expected_error"),
    [
        (
            {"name": "threadId", "type": "string", "allowedOperators": ["eq"]},
            "event.waitFilterFields.id",
        ),
        (
            {
                "id": "objectId",
                "type": "string",
                "allowedOperators": ["eq"],
                "allowedValues": [" accepted "],
            },
            "invalid allowedValues for calendar.event_updated.objectId",
        ),
        (
            {"id": "objectId", "type": "integer", "allowedOperators": ["eq"]},
            "invalid type for calendar.event_updated.objectId",
        ),
        (
            {"id": "objectId", "type": "string", "allowedOperators": []},
            "invalid allowedOperators for calendar.event_updated.objectId",
        ),
    ],
    ids=["missing-field-id", "invalid-allowed-values", "invalid-type", "invalid-allowed-operators"],
)
async def test_goal_wait_event_catalog_cache_does_not_store_invalid_responses(
    monkeypatch: pytest.MonkeyPatch,
    invalid_field: dict[str, Any],
    expected_error: str,
) -> None:
    valid_response = primitives.fetch_workflow_event_catalog.return_value
    invalid_response = json.loads(json.dumps(valid_response))
    invalid_response["journeyEventCatalog"]["sources"][0]["events"][0]["waitFilterFields"] = [invalid_field]
    fetch_catalog = AsyncMock(side_effect=[invalid_response, valid_response])
    monkeypatch.setattr(primitives, "fetch_workflow_event_catalog", fetch_catalog)

    with pytest.raises(ToolError, match=expected_error) as exc_info:
        await list_goal_wait_events()

    assert exc_info.value.error_type == "GOAL_WAIT_EVENT_CATALOG_INVALID"
    assert (await list_goal_wait_events())["result"] == "ok"
    await list_goal_wait_events()
    assert fetch_catalog.await_count == 2


async def test_list_goal_wait_events_filters_to_exact_event(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch_catalog = AsyncMock(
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
                                    {
                                        "id": "threadId",
                                        "name": "threadId",
                                        "type": "string",
                                        "allowedOperators": ["eq", "equals"],
                                    },
                                    {
                                        "id": "direction",
                                        "name": "direction",
                                        "type": "string",
                                        "allowedOperators": ["eq", "equals"],
                                        "allowedValues": ["INBOUND", "OUTBOUND"],
                                    },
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
                                "waitFilterFields": [
                                    {
                                        "id": "messageId",
                                        "name": "messageId",
                                        "type": "string",
                                        "allowedOperators": ["eq", "equals"],
                                    }
                                ],
                                "defaultWaitFilter": None,
                            },
                        ],
                    }
                ]
            }
        }
    )
    monkeypatch.setattr(primitives, "fetch_workflow_event_catalog", fetch_catalog)

    result = await list_goal_wait_events(event_id="mail.email_received")

    assert result["filtered_by"] == {"event_id": "mail.email_received"}
    assert result["event"]["event_id"] == "mail.email_received"
    assert result["event"]["event_type"] == "email_received"
    assert [event["event_type"] for event in result["sources"][0]["events"]] == ["email_received"]


async def test_list_goal_wait_events_rejects_malformed_event_id() -> None:
    with pytest.raises(ToolError, match="event_id must be an exact catalog event id"):
        await list_goal_wait_events(event_id="calendar.calendar.event_updated")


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


def test_wait_until_schema_states_which_wait_type_each_field_applies_to() -> None:
    """Fails when the provider-facing wait_until schema stops stating each wait mode's fields."""
    assert wait_until.get().get_tool_definition()["function"]["parameters"] == {
        "type": "object",
        "properties": {
            "purpose": {
                "description": (
                    "User-visible reason the active goal is pausing, without workflow/node implementation details."
                ),
                "maxLength": 4000,
                "minLength": 1,
                "type": "string",
            },
            "wait_type": {
                "description": "Wait mode: timer, date, or event. Each mode has its own required fields.",
                "enum": ["timer", "date", "event"],
                "type": "string",
            },
            "duration_value": {
                "minimum": 1,
                "type": ["integer", "null"],
                "default": None,
                "description": (
                    "Positive duration value paired with duration_unit. "
                    "Required when wait_type is 'timer'; otherwise omit it or pass null."
                ),
            },
            "duration_unit": {
                "anyOf": [{"enum": ["seconds", "minutes", "hours", "days"], "type": "string"}, {"type": "null"}],
                "default": None,
                "description": (
                    "One of seconds, minutes, hours, or days. "
                    "Required when wait_type is 'timer'; otherwise omit it or pass null."
                ),
            },
            "target_date": {
                "minLength": 1,
                "type": ["string", "null"],
                "default": None,
                "description": (
                    "Future RFC3339 datetime with timezone, for example 2026-07-10T09:00:00-04:00. "
                    "Required when wait_type is 'date'; otherwise omit it or pass null."
                ),
            },
            "event_id": {
                "maxLength": 241,
                "minLength": 3,
                "type": ["string", "null"],
                "default": None,
                "description": (
                    "Exact catalog event_id copied from list_goal_wait_events, such as calendar.event_updated or "
                    "slack.message_posted. Use this single field for event waits; do not split it into "
                    "source/event_type. Required when wait_type is 'event'; otherwise omit it or pass null."
                ),
            },
            "event_filter": {
                "additionalProperties": True,
                "type": ["object", "null"],
                "default": None,
                "description": (
                    "Non-empty structured filter evaluated against ingested workflow event payloads. Use "
                    "list_goal_wait_events for available fields and default filters. "
                    "Required when wait_type is 'event'; otherwise omit it or pass null."
                ),
            },
            "check_in_after_seconds": {
                "minimum": 1,
                "type": ["integer", "null"],
                "default": None,
                "description": (
                    "Optional seconds before the automatic reassessment branch fires for external waits. "
                    "Defaults to the tenant goal check-in setting. "
                    "Only valid when wait_type is 'event'; otherwise omit it or pass null."
                ),
            },
            "metadata": {
                "additionalProperties": True,
                "type": ["object", "null"],
                "default": None,
                "description": "Optional JSON object with semantic context for the wait.",
            },
        },
        "required": ["purpose", "wait_type"],
    }


def test_wait_for_any_branch_schema_states_which_wait_type_each_field_applies_to() -> None:
    """Fails when wait_for_any branch items stop stating each wait mode's fields."""
    branch = wait_for_any.get().get_tool_definition()["function"]["parameters"]["properties"]["branches"]["items"]
    wait_fields = ("duration_value", "duration_unit", "target_date", "event_id", "event_filter")
    single = wait_until.get().get_tool_definition()["function"]["parameters"]["properties"]

    assert {name: branch["properties"][name] for name in wait_fields} == {name: single[name] for name in wait_fields}


_EVENT_FILTER = {"filters": [{"field": "attendee_email", "operator": "eq", "value": "ada@example.com"}]}


@pytest.mark.parametrize(
    "arguments",
    [
        {"wait_type": "timer", "duration_unit": "days"},
        {"wait_type": "timer", "duration_value": 1},
        {"wait_type": "timer", "duration_value": 1, "duration_unit": "days", "target_date": "2026-07-10T09:00:00Z"},
        {"wait_type": "timer", "duration_value": 1, "duration_unit": "days", "check_in_after_seconds": 3600},
        {"wait_type": "date"},
        {"wait_type": "date", "target_date": "2026-07-10T09:00:00Z", "event_id": "calendar.event_updated"},
        {"wait_type": "event", "event_filter": _EVENT_FILTER},
        {"wait_type": "event", "event_id": "calendar.event_updated"},
        {
            "wait_type": "event",
            "event_id": "calendar.event_updated",
            "event_filter": _EVENT_FILTER,
            "duration_value": 1,
        },
    ],
)
def test_wait_until_rejects_fields_of_another_wait_type_at_the_tool_boundary(arguments: dict[str, Any]) -> None:
    """Fails when a wait missing its mode's field, or carrying another mode's field, passes validation.

    Before AppliesWhen, fields of other modes were silently dropped and check_in_after_seconds on a timer/date wait
    was ignored with a notice; mocked eval-environment tools never run the tool body at all.
    """
    with pytest.raises(ToolValidationError) as exc_info:
        wait_until.get().validate_parameters({"purpose": "Pause until later", **arguments})

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]


@pytest.mark.parametrize(
    "branch",
    [
        {"id": "timeout", "wait_type": "timer", "duration_value": 2},
        {"id": "deadline", "wait_type": "date", "target_date": "2026-07-10T09:00:00Z", "duration_value": 2},
        {"id": "reply", "wait_type": "event", "event_id": "mail.email_received"},
    ],
)
def test_wait_for_any_rejects_branch_fields_of_another_wait_type_at_the_tool_boundary(branch: dict[str, Any]) -> None:
    """Fails when a wait_for_any branch missing its mode's field, or carrying another mode's field, validates."""
    arguments = {
        "purpose": "Wait for a reply or a timeout",
        "branches": [branch, {"id": "fallback", "wait_type": "timer", "duration_value": 1, "duration_unit": "days"}],
    }

    with pytest.raises(ToolValidationError) as exc_info:
        wait_for_any.get().validate_parameters(arguments)

    assert [(error["field"], error["error_type"]) for error in exc_info.value.details["validation_errors"]] == [
        ("branches.0", "value_error")
    ]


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
    assert payload.actor_type == "agent"
    assert payload.actor_id == "tool_call_1"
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
        event_filter={
            "filterGroups": [{"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]}]
        },
        metadata={"meetingId": "meeting_1"},
        **_runtime_kwargs(),
    )

    payload = request_primitive.await_args.args[0]
    assert payload.wait_kind == "wait_for_any"
    assert payload.expected_fire_at is not None
    assert payload.health_check_at is not None
    assert payload.expected_event == {
        "branches": [
            {"id": "condition_met", "waitType": "event"},
            {"id": "check_in", "waitType": "timer"},
        ],
    }
    assert payload.metadata["primitive"] == "wait_for_any"
    assert payload.metadata["requestedPrimitive"] == "wait_until"
    assert payload.metadata["autoCheckIn"] is True
    assert payload.metadata["autoCheckInSeconds"] == primitives.GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS
    assert payload.metadata["waitSignature"]["config"] == request_primitive.await_args.kwargs["config"]
    assert '"race"' not in json.dumps(
        {"expected_event": payload.expected_event, "metadata": payload.metadata},
        sort_keys=True,
    )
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
                    "eventFilter": {
                        "filterGroups": [
                            {"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]}
                        ]
                    },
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
    assert payload.metadata["primitive"] == "wait_for_any"
    assert payload.metadata["requestedPrimitive"] == "wait_until"
    assert payload.metadata["autoCheckIn"] is True
    assert payload.metadata["autoCheckInSeconds"] == 7200
    assert request_primitive.await_args.kwargs["config"]["branches"][-1]["durationValue"] == 7200


async def test_wait_until_event_requires_event_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="event_filter must be a non-empty JSON object"):
        await wait_until(
            purpose="Waiting for a calendar event update",
            wait_type="event",
            event_id="calendar.event_updated",
            event_filter={},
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


async def test_wait_until_event_rejects_malformed_filter_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch_catalog = AsyncMock()
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(primitives, "fetch_workflow_event_catalog", fetch_catalog)
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match=r"event_filter\.filters\[1\] must be a JSON object"):
        await wait_until(
            purpose="Waiting for a reply",
            wait_type="event",
            event_id="mail.email_received",
            event_filter={
                "filters": [
                    {"field": "threadId", "operator": "eq", "value": "thread_1"},
                    "malformed",
                ]
            },
            **_runtime_kwargs(),
        )

    fetch_catalog.assert_not_awaited()
    request_primitive.assert_not_awaited()


@pytest.mark.parametrize(
    ("event_filter", "expected_error"),
    [
        (
            {
                "filters": [{"field": "threadId", "operator": "eq", "value": "thread_1"}],
                "filterGroups": [{"filters": [{"field": "provider", "operator": "eq", "value": "google"}]}],
            },
            "cannot contain both filters and filterGroups",
        ),
        (
            {
                "join": "or",
                "filterGroups": [
                    {"filters": []},
                    {"filters": [{"field": "threadId", "operator": "eq", "value": "thread_1"}]},
                ],
            },
            r"filterGroups\[0\]\.filters must contain at least one rule",
        ),
    ],
    ids=["mixed-child-keys", "empty-nested-group"],
)
async def test_wait_until_event_rejects_ambiguous_filter_groups(
    monkeypatch: pytest.MonkeyPatch,
    event_filter: dict[str, Any],
    expected_error: str,
) -> None:
    fetch_catalog = AsyncMock()
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(primitives, "fetch_workflow_event_catalog", fetch_catalog)
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match=expected_error):
        await wait_until(
            purpose="Waiting for a reply",
            wait_type="event",
            event_id="mail.email_received",
            event_filter=event_filter,
            **_runtime_kwargs(),
        )

    fetch_catalog.assert_not_awaited()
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


async def test_wait_until_event_rejects_operator_not_published_for_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(
        ToolError,
        match=r"mail\.email_received\.threadId.*type string.*operator gt.*eq, equals",
    ):
        await wait_until(
            purpose="Waiting for a reply",
            wait_type="event",
            event_id="mail.email_received",
            event_filter={"filters": [{"field": "threadId", "operator": "gt", "value": "thread_1"}]},
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_until_event_passes_allowed_typed_operator_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)
    event_filter = {"filters": [{"field": "startDateTime", "operator": "after", "value": "2026-08-03T12:00:00Z"}]}

    await wait_until(
        purpose="Waiting for the meeting to start",
        wait_type="event",
        event_id="calendar.event_updated",
        event_filter=event_filter,
        **_runtime_kwargs(),
    )

    assert request_primitive.await_args.kwargs["config"]["branches"][0]["eventFilter"] == event_filter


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
    assert payload.metadata["waitSignature"]["config"] == config
    assert all("to" not in branch for branch in config["branches"])


async def test_wait_for_any_rejects_duplicate_with_different_branch_cosmetics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("waiting")))
    monkeypatch.setattr(
        primitives.GoalService,
        "list_continuations",
        AsyncMock(
            return_value=[
                _continuation(extra_metadata={"waitSignature": _wait_for_any_signature(object_id="meeting_1")})
            ]
        ),
    )
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="already owns this wait"):
        await wait_for_any(
            purpose="Wait for acceptance or timeout",
            branches=[
                WaitBranchInput(
                    id="new_acceptance_id",
                    label="A different label",
                    wait_type="event",
                    event_id="calendar.event_updated",
                    event_filter={"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
                ),
                WaitBranchInput(
                    id="new_timeout_id",
                    label="Another label",
                    wait_type="timer",
                    duration_value=2,
                    duration_unit="hours",
                ),
            ],
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_rejects_invalid_active_wait_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("waiting")))
    monkeypatch.setattr(
        primitives.GoalService,
        "list_continuations",
        AsyncMock(return_value=[_continuation(extra_metadata={"waitSignature": {}})]),
    )
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(ToolError, match="invalid waitSignature.config"):
        await delay(
            purpose="Wait before retrying",
            duration_value=5,
            duration_unit="minutes",
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_for_any_allows_different_event_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("waiting")))
    monkeypatch.setattr(
        primitives.GoalService,
        "list_continuations",
        AsyncMock(
            return_value=[
                _continuation(extra_metadata={"waitSignature": _wait_for_any_signature(object_id="meeting_1")})
            ]
        ),
    )
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    await wait_for_any(
        purpose="Wait for a different meeting or timeout",
        branches=[
            WaitBranchInput(
                id="accepted",
                wait_type="event",
                event_id="calendar.event_updated",
                event_filter={"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_2"}]},
            ),
            WaitBranchInput(id="timeout", wait_type="timer", duration_value=2, duration_unit="hours"),
        ],
        **_runtime_kwargs(),
    )

    request_primitive.assert_awaited_once()


async def test_wait_for_any_maps_event_and_timer_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    request_primitive = AsyncMock(return_value=_result())
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    await wait_for_any(
        purpose="Wait for either a reply or two minutes",
        branches=[
            WaitBranchInput.model_validate(branch)
            for branch in [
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
            ]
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
                WaitBranchInput.model_validate(branch)
                for branch in [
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
                ]
            ],
            **_runtime_kwargs(),
        )

    request_primitive.assert_not_awaited()


async def test_wait_for_any_rejects_nested_operator_not_published_for_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    request_primitive = AsyncMock()
    monkeypatch.setattr(primitives, "request_goal_workflow_primitive", request_primitive)

    with pytest.raises(
        ToolError,
        match=r"mail\.email_received\.threadId.*type string.*operator gt.*eq, equals",
    ):
        await wait_for_any(
            purpose="Wait for either a reply or two minutes",
            branches=[
                WaitBranchInput.model_validate(branch)
                for branch in [
                    {
                        "id": "reply_received",
                        "wait_type": "event",
                        "event_id": "mail.email_received",
                        "event_filter": {
                            "filterGroups": [
                                {"filters": [{"field": "threadId", "operator": "gt", "value": "thread_1"}]}
                            ]
                        },
                    },
                    {"id": "timeout", "wait_type": "timer", "duration_value": 2, "duration_unit": "minutes"},
                ]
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


def test_goal_runtime_wait_tools_are_visible_only_for_active_goals() -> None:
    for tool_func in (delay, list_goal_wait_events, wait_until, wait_for_any):
        tool_instance = tool_func.get()
        assert tool_instance.runtime_visibility == "goal_mode"
        assert tool_instance.approval_config is None


def test_goal_wait_tool_definitions_teach_only_valid_next_steps() -> None:
    catalog_description = list_goal_wait_events.get().get_tool_definition()["function"]["description"]
    assert "API-owned catalog" in catalog_description
    assert "Requires an active goal" not in catalog_description

    for tool_func in (delay, wait_until, wait_for_any):
        description = tool_func.get().get_tool_definition()["function"]["description"]
        assert "goal is paused, tell the user — only they can resume it" in description
        assert "existing continuation owns it" in description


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
