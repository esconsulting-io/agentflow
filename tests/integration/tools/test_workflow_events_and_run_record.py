"""The workflow event catalog and the run record that automations and goals share (CORE-A2).

- search_workflow_events is the one read of the workflow event catalog for both automations
  (surface="automation", events that publish automationFilterFields, with a ready example) and goal waits
  (surface="goal_wait", waitFilterFields); the goal wait validator checks filters against the same parsed
  catalog.
- A workflow run's chat response carries every tool call it made and the artifacts it created, next to its approvals,
  so the workflow engine can show what a run did.

Driven through the production Tool.run path against a migrated tenant database. The workflow event provider (the
API's journeyEventCatalog) is a recording stand-in at the extension seam.
"""

from __future__ import annotations

import json
from typing import Any
import uuid

import pytest

from agentflow_core.app.endpoints.chat_replay import _workflow_run_record_payload
from agentflow_core.bundled.tools.goals import primitives
from agentflow_core.bundled.tools.workflows import events as workflow_events
from agentflow_core.bundled.tools.workflows.events import search_workflow_events
from agentflow_core.context.tool_context import clear_context, get_user_id
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import ArtifactInstance, ArtifactModel
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.executable import EventType
from agentflow_core.plugins.workflow_events import (
    WorkflowEventWaitCancellation,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
    workflow_event_provider_registry,
)
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]

_OWNER = canonical_test_user_id("workflow-events-reader")


@pytest.fixture(autouse=True)
async def _bind_workflow_events_reader(processing_tenant: str):
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=_OWNER)
    try:
        async with tenant_context(processing_tenant):
            yield
    finally:
        clear_context()


async def _run_tool(tool: Tool, arguments: dict[str, Any], request_context: RuntimeContext) -> list[Any]:
    owner = get_user_id()
    assert owner is not None
    conversation = await ConversationService.create_conversation(owner_user_id=owner, title="authoring")
    events: list[Any] = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(
            call_id=f"call_{uuid.uuid4().hex[:12]}",
            conversation_id=conversation.id,
            request_context=request_context,
        ),
        input=json.dumps(arguments),
        stream=True,
        verbose=False,
    ):
        events.append(event)
    return events


def _final_result(events: list[Any]) -> Any:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == []
    [end] = [event for event in events if event.type == EventType.END]
    return end.content["result"]


def _tool_error(events: list[Any]) -> dict[str, Any]:
    assert [event for event in events if event.type == EventType.END] == []
    [error] = [event.content for event in events if event.type == EventType.ERROR]
    return error


# --- CORE-A2: search_workflow_events for automations and goal waits ------------------------------------------------


def _field(field_id: str, label: str, field_type: str, operators: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "id": field_id,
        "name": field_id,
        "label": label,
        "type": field_type,
        "filterGroup": "event",
        "filterGroupLabel": "Event",
        "allowedOperators": operators,
        **extra,
    }


_CATALOG = {
    "journeyEventCatalog": {
        "sources": [
            {
                "id": "contoso",
                "label": "Data change",
                "icon": "keyword-tag",
                "events": [
                    {
                        "source": "contoso",
                        "eventType": "field_changed",
                        "label": "Field value changed",
                        "description": "When a tracked field on a record changes, such as a deal's stage or amount",
                        "icon": "keyword-tag",
                        "supportedSurfaces": ["entry_trigger", "wait_until", "wait_for_any"],
                        "objectTypes": ["*"],
                        "automationFilterFields": [
                            _field(
                                "object_type",
                                "Record type",
                                "string",
                                ["eq"],
                                allowedValues=["opportunities", "accounts", "contacts"],
                                required=True,
                            ),
                            _field("field", "Field", "string", ["eq"], required=True),
                            _field("to", "New value", "string", ["eq", "in"]),
                        ],
                        "waitFilterFields": [
                            _field("objectId", "Object ID", "string", ["eq"]),
                            _field("fieldName", "Field name", "string", ["eq"]),
                        ],
                        "automationExample": {
                            "kind": "event",
                            "event_id": "contoso.field_changed",
                            "filters": [
                                {"field": "object_type", "operator": "eq", "value": "opportunities"},
                                {"field": "field", "operator": "eq", "value": "stageName"},
                                {"field": "to", "operator": "eq", "value": "closedwon"},
                            ],
                        },
                    }
                ],
            },
            {
                "id": "mail",
                "label": "Mail",
                "icon": "email",
                "events": [
                    {
                        "source": "mail",
                        "eventType": "email_received",
                        "label": "Email received",
                        "description": "When an inbound email arrives",
                        "icon": "email",
                        "supportedSurfaces": ["entry_trigger", "wait_until", "wait_for_any"],
                        "objectTypes": ["emails"],
                        "automationFilterFields": [
                            _field("mailbox", "Mailbox", "string", ["eq"], allowedValues=["me"], default="me"),
                            _field("direction", "Direction", "string", ["eq"], allowedValues=["INBOUND", "OUTBOUND"]),
                        ],
                        "automationExample": {
                            "kind": "event",
                            "event_id": "mail.email_received",
                            "filters": [
                                {"field": "mailbox", "operator": "eq", "value": "me"},
                                {"field": "direction", "operator": "eq", "value": "INBOUND"},
                            ],
                        },
                        "waitFilterFields": [
                            _field("threadId", "Thread ID", "string", ["eq"]),
                            _field("direction", "Direction", "string", ["eq"], allowedValues=["INBOUND", "OUTBOUND"]),
                        ],
                        "defaultWaitFilter": {
                            "filters": [{"field": "threadId", "operator": "eq", "value": "{{primary_object.threadId}}"}]
                        },
                    },
                    {
                        "source": "mail",
                        "eventType": "goal_only_ping",
                        "label": "Goal-only ping",
                        "description": "Only goals can wait for this",
                        "icon": "email",
                        # A builder entry-trigger event with no automation filters is not an automation event.
                        "supportedSurfaces": ["entry_trigger", "wait_until"],
                        "objectTypes": ["emails"],
                        "automationFilterFields": None,
                        "waitFilterFields": [_field("threadId", "Thread ID", "string", ["eq"])],
                    },
                ],
            },
        ]
    }
}


class _CatalogProvider:
    """The API's journeyEventCatalog answer, recorded: counts the reads that reach the provider."""

    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response
        self.reads: list[str] = []

    async def fetch_event_catalog(self, *, tool_name: str) -> dict[str, Any]:
        self.reads.append(tool_name)
        return json.loads(json.dumps(self.response))

    async def start_external_wait(self, request: WorkflowEventWaitRequest) -> WorkflowEventWaitHandle:
        raise AssertionError("catalog reads never start waits")

    async def cancel_external_wait(self, request: WorkflowEventWaitCancellation) -> None:
        raise AssertionError("catalog reads never cancel waits")


@pytest.fixture
def catalog_provider(monkeypatch: pytest.MonkeyPatch):
    provider = _CatalogProvider(_CATALOG)
    previous = workflow_event_provider_registry.snapshot()
    workflow_event_provider_registry.restore(provider)
    monkeypatch.setattr(workflow_events._catalog, "entry", None)
    try:
        yield provider
    finally:
        workflow_event_provider_registry.restore(previous)


async def _search_events(**arguments: Any) -> list[Any]:
    return await _run_tool(search_workflow_events.get(), arguments, RuntimeContext(memory_enabled=True))


async def _search(**arguments: Any) -> dict[str, Any]:
    return _final_result(await _search_events(**arguments))


@pytest.mark.asyncio
async def test_search_workflow_events_serves_automations_and_goal_waits_from_one_catalog(catalog_provider) -> None:
    automation = await _search(surface="automation")
    assert automation["event_ids"] == ["contoso.field_changed", "mail.email_received"]
    [field_changed, email] = automation["events"]
    assert [field["id"] for field in field_changed["filter_fields"]] == ["object_type", "field", "to"]
    assert field_changed["filter_fields"][0] == {
        "id": "object_type",
        "label": "Record type",
        "type": "string",
        "operators": ["eq"],
        "allowed_values": ["opportunities", "accounts", "contacts"],
        "required": True,
    }
    assert field_changed["example"]["filters"][2] == {"field": "to", "operator": "eq", "value": "closedwon"}
    assert email["filter_fields"][0]["default"] == "me"
    assert email["example"]["event_id"] == "mail.email_received"
    assert "default_filter" not in email
    assert "required field" in automation["filter_contract"]

    goal_wait = await _search(surface="goal_wait")
    assert goal_wait["event_ids"] == ["contoso.field_changed", "mail.email_received", "mail.goal_only_ping"]
    goal_email = goal_wait["events"][1]
    assert [field["id"] for field in goal_email["filter_fields"]] == ["threadId", "direction"]
    # A default filter with template placeholders is never offered to the model.
    assert "default_filter" not in goal_email
    assert "example" not in goal_email
    assert "template placeholders are rejected" in goal_wait["filter_contract"]

    # One provider read serves both surfaces within the cache window.
    assert catalog_provider.reads == ["search_workflow_events"]


@pytest.mark.asyncio
async def test_automation_requires_a_ready_example_without_hiding_goal_waits(catalog_provider) -> None:
    partial = json.loads(json.dumps(_CATALOG))
    del partial["journeyEventCatalog"]["sources"][0]["events"][0]["automationExample"]
    catalog_provider.response = partial

    automation = await _search(surface="automation")
    assert automation["event_ids"] == ["mail.email_received"]
    assert [event["event_id"] for event in automation["events"]] == ["mail.email_received"]
    goal_wait = await _search(surface="goal_wait")
    assert goal_wait["event_ids"] == ["contoso.field_changed", "mail.email_received", "mail.goal_only_ping"]


@pytest.mark.asyncio
async def test_search_workflow_events_query_and_exact_event(catalog_provider) -> None:
    by_query = await _search(surface="automation", query="when a deal stage changes")
    assert [event["event_id"] for event in by_query["events"]] == ["contoso.field_changed"]
    # No match still lists every event on the surface.
    nothing = await _search(surface="automation", query="zebra")
    assert nothing["events"] == []
    assert nothing["event_ids"] == ["contoso.field_changed", "mail.email_received"]

    exact = await _search(surface="goal_wait", event_id="mail.goal_only_ping")
    assert [event["event_id"] for event in exact["events"]] == ["mail.goal_only_ping"]

    unknown = _tool_error(await _search_events(surface="automation", event_id="mail.goal_only_ping"))
    assert unknown["error_type"] == "WORKFLOW_EVENT_NOT_FOUND"
    assert "contoso.field_changed, mail.email_received" in unknown["error_message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("type_name", "contoso.field_changed.object_type"),
        ("type_shape", "contoso.field_changed.object_type"),
        ("surfaces_shape", "event.supportedSurfaces"),
    ],
)
async def test_a_malformed_catalog_fails_loudly(catalog_provider, fault, message) -> None:
    broken = json.loads(json.dumps(_CATALOG))
    event = broken["journeyEventCatalog"]["sources"][0]["events"][0]
    if fault == "surfaces_shape":
        event["supportedSurfaces"] = [{}]
    else:
        event["automationFilterFields"][0]["type"] = "integer" if fault == "type_name" else []
    catalog_provider.response = broken
    invalid = _tool_error(await _search_events(surface="automation"))
    assert invalid["error_type"] == "WORKFLOW_EVENT_CATALOG_INVALID"
    assert message in invalid["error_message"]

    # A repaired provider must be usable on the next request, without waiting
    # for a malformed cached response to expire.
    catalog_provider.response = json.loads(json.dumps(_CATALOG))
    recovered = await _search(surface="automation")
    assert recovered["event_ids"] == ["contoso.field_changed", "mail.email_received"]
    assert len(catalog_provider.reads) == 2


@pytest.mark.asyncio
async def test_event_catalog_cache_does_not_cross_caller_identity(catalog_provider, processing_tenant) -> None:
    first = await _search(surface="automation")
    assert first["events"][0]["label"] == "Field value changed"
    other = json.loads(json.dumps(_CATALOG))
    other["journeyEventCatalog"]["sources"][0]["events"][0]["label"] = "Second user's catalog"
    catalog_provider.response = other
    set_full_context_fixture(
        bearer_token=None, tenant_id=processing_tenant, user_id=canonical_test_user_id("other-event-reader")
    )
    second = await _search(surface="automation")
    assert second["events"][0]["label"] == "Second user's catalog"
    assert len(catalog_provider.reads) == 2


@pytest.mark.asyncio
async def test_goal_wait_filters_are_validated_against_the_goal_wait_surface(catalog_provider) -> None:
    def event_wait(field: str, value: str) -> dict[str, Any]:
        return {
            "waitType": "event",
            "source": "mail",
            "eventType": "email_received",
            "eventFilter": {"filters": [{"field": field, "operator": "eq", "value": value}]},
        }

    await primitives._validate_event_wait_fields(event_wait("threadId", "thread-1"), tool_name="wait_until")
    # `mailbox` is an automation filter field, not a goal wait field.
    with pytest.raises(ToolError, match="Use only filter_fields: direction, threadId"):
        await primitives._validate_event_wait_fields(event_wait("mailbox", "me"), tool_name="wait_until")
    with pytest.raises(ToolError, match="must be one of INBOUND, OUTBOUND"):
        await primitives._validate_event_wait_fields(event_wait("direction", "SIDEWAYS"), tool_name="wait_until")


# --- CORE-A2: tool calls and created artifacts in the workflow run response -----------------------------------------


@pytest.mark.asyncio
async def test_workflow_run_response_lists_each_tool_call_and_created_artifact() -> None:
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, title="Monday summary run")
    db = await get_database()
    root_call_id = f"agent_{uuid.uuid4().hex[:10]}"
    seq = 100

    async def part(part_type: str, call_id: str, name: str, status: str, parent: str | None = None) -> None:
        nonlocal seq
        seq += 1
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=f"part_{uuid.uuid4().hex[:12]}",
                conversation_id=conversation.id,
                part_type=part_type,
                seq=seq,
                call_id=call_id,
                parent_call_id=parent or root_call_id,
                root_call_id=root_call_id,
                tool_name=name,
                status=status,
            )
        )

    await part("tool_request", "call_search", "search_records", "running")
    await part("sub_agent_request", "call_records", "RecordsAgent", "running")
    await part("tool_request", "call_get", "get_record", "running", parent="call_records")
    await part("tool_response", "call_get", "get_record", "completed", parent="call_records")
    await part("sub_agent_response", "call_records", "RecordsAgent", "completed")
    await part("tool_response", "call_search", "search_records", "failed")
    await part("tool_request", "call_slack", "send_slack_message", "running")
    artifact_type = f"run_report_{uuid.uuid4().hex[:8]}"
    async with db.async_session_factory() as session:
        session.add(ArtifactModel(id=uuid.uuid4(), name=artifact_type, description="Run report", label="Run report"))
        await session.commit()
    # Pre-existing workflow business history, not a live artifact producer.
    artifact = ArtifactInstance(
        id=str(uuid.uuid4()),
        conversation_id=conversation.id,
        artifact_type=artifact_type,
        content={"title": "Pipeline summary", "html": "<p>ok</p>"},
        state={},
        created_by_part_id=root_call_id,
    )
    async with db.async_session_factory() as session, session.begin():
        session.add(artifact)

    payload = await _workflow_run_record_payload(conversation.id, {"node_key": "agent_chat"})

    assert payload["tool_calls"] == [
        {"name": "search_records", "status": "failed"},
        {"name": "RecordsAgent", "status": "completed"},
        {"name": "get_record", "status": "completed"},
        {"name": "send_slack_message", "status": "running"},
    ]
    assert payload["artifacts_created"] == [
        {"artifact_id": artifact.id, "artifact_type": artifact_type, "title": "Pipeline summary"}
    ]
    assert "approval_requests" not in payload
    # Only workflow runs carry the record.
    assert await _workflow_run_record_payload(conversation.id, None) == {}
