from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from framework.registry import tool_registry
from framework.tools.runtime_context import build_tool_runtime_context
from tools.automation import automation_tools
from tools.automation.automation_tools import (
    _artifact_id_from_automation,
    _automation_trigger_kind,
    _build_agent_request,
    _build_trigger,
    _compact_automation_row,
    _existing_create_result,
    _fetch_automation_trigger_lists,
    _generic_automation_trigger,
    _is_generic_automation_journey,
    _metadata_update_for_current_conversation,
    _persist_claimed_artifact_or_delete_automation,
    _update_attached_artifact,
    _validate_create_shape,
    _validate_update_shape,
    create_automation,
    get_automation,
    list_automations,
    update_automation,
)

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _runtime():
    return build_tool_runtime_context(call_id="call_create_1", conversation_id="conv_123")


@pytest.fixture(autouse=True)
def _no_active_goal(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(automation_tools.GoalService, "get_active_goal", AsyncMock(return_value=None))


def _validate_create_shape_with_defaults(**overrides):
    args = {
        "tool_name": "create_automation",
        "nodes": None,
        "edges": None,
        "instructions": "Check later.",
        "title": None,
        "selected_tools": None,
        "tool_approval_policies": None,
        "knowledge_bases": None,
        "skills": None,
        "artifacts": None,
        "model": None,
        "temperature": None,
        "max_tokens": None,
        "max_turns": None,
        "enable_reflection": None,
        "reasoning_effort": None,
        "verbose": None,
    }
    args.update(overrides)
    return _validate_create_shape(**args)


def _validate_update_shape_with_defaults(**overrides):
    args = {
        "tool_name": "update_automation",
        "trigger_kind": None,
        "run_at": None,
        "schedule": None,
        "timezone": None,
        "run_immediately": None,
        "expires_at": None,
        "event_config": None,
    }
    args.update(overrides)
    return _validate_update_shape(**args)


def test_automation_tool_schemas_document_every_model_facing_parameter():
    expected_properties_by_tool = {
        "create_automation": {
            "artifacts",
            "edges",
            "enable_reflection",
            "event_config",
            "expires_at",
            "instructions",
            "knowledge_bases",
            "launch",
            "max_tokens",
            "max_turns",
            "model",
            "name",
            "nodes",
            "object_type",
            "reasoning_effort",
            "run_at",
            "run_immediately",
            "schedule",
            "selected_tools",
            "skills",
            "target",
            "temperature",
            "timezone",
            "title",
            "tool_approval_policies",
            "trigger_kind",
            "verbose",
            "workflow_type",
        },
        "update_automation": {
            "artifact_id",
            "artifacts",
            "enable_reflection",
            "event_config",
            "expires_at",
            "instructions",
            "journey_uuid",
            "knowledge_bases",
            "max_tokens",
            "max_turns",
            "model",
            "name",
            "object_type",
            "reasoning_effort",
            "run_at",
            "run_immediately",
            "schedule",
            "selected_tools",
            "skills",
            "target",
            "temperature",
            "timezone",
            "title",
            "tool_approval_policies",
            "trigger_kind",
            "verbose",
        },
    }

    for wrapped_tool in (create_automation, update_automation):
        tool = wrapped_tool.tool_instance
        properties = tool.input_schema_openai["properties"]

        assert set(properties) == expected_properties_by_tool[tool.name]
        for name, schema in properties.items():
            description = schema.get("description")
            assert isinstance(description, str), f"{name} description is not a string"
            assert description.strip(), f"{name} has empty description"
            assert description != f"Parameter {name}", f"{name} has placeholder description"
            assert not description.startswith("Parameter "), f"{name} has placeholder description"

    update_properties = update_automation.tool_instance.input_schema_openai["properties"]
    journey_uuid_description = update_properties["journey_uuid"]["description"]
    assert "journey" in journey_uuid_description.lower()
    assert "UUID" in journey_uuid_description


def test_automation_tool_descriptions_include_trigger_requirements():
    for wrapped_tool in (create_automation, update_automation):
        description = wrapped_tool.tool_instance.description

        assert "ONE_TIME requires run_at" in description
        assert "RECURRING requires schedule and timezone" in description
        assert "EVENT requires event_config" in description


def test_create_shape_rejects_agent_request_fields_with_explicit_nodes():
    with pytest.raises(ToolError, match="agent request fields cannot be used with explicit nodes"):
        _validate_create_shape_with_defaults(nodes=[], instructions="Ignored instructions")


def test_create_shape_rejects_edges_without_nodes():
    with pytest.raises(ToolError, match="edges require explicit nodes"):
        _validate_create_shape_with_defaults(edges=[])


def test_update_shape_rejects_trigger_fields_without_trigger_kind():
    with pytest.raises(ToolError, match="trigger_kind is required"):
        _validate_update_shape_with_defaults(schedule="0 * * * *")


def test_update_shape_allows_updates_without_trigger_fields():
    _validate_update_shape_with_defaults()


def test_metadata_update_sends_explicit_null_when_target_removed():
    assert _metadata_update_for_current_conversation(
        conversation_id="conv_123",
        artifact_id="art_123",
        target="none",
    ) == {
        "artifactId": "art_123",
        "target": None,
    }


def test_metadata_update_does_not_rewrite_source_when_target_changes():
    assert _metadata_update_for_current_conversation(
        conversation_id="conv_123",
        artifact_id=None,
        target="current_conversation",
    ) == {"target": {"type": "conversation", "id": "conv_123"}}


def test_existing_create_result_allows_stale_creation_claim_retry():
    existing = SimpleNamespace(
        id="art_claim",
        content={"name": "Hourly check-in", "status": "CREATING"},
        state={
            "sync_status": "syncing",
            "last_operation_at": (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat(),
        },
    )

    assert _existing_create_result(existing, "create_automation") is None


@pytest.mark.asyncio
async def test_create_automation_rejects_active_goal_wait_fallback(monkeypatch):
    get_active_goal = AsyncMock(return_value=SimpleNamespace(goal=SimpleNamespace(status="in_progress")))
    get_artifact = AsyncMock()
    monkeypatch.setattr(automation_tools.GoalService, "get_active_goal", get_active_goal)
    monkeypatch.setattr(automation_tools, "get_automation_artifact", get_artifact)

    with pytest.raises(ToolError, match="not the goal wait engine"):
        await create_automation(
            name="Reply watcher",
            trigger_kind="EVENT",
            instructions="Watch for a reply.",
            event_config={"source": "mail", "eventType": "email_received"},
            runtime=_runtime(),
        )

    get_active_goal.assert_awaited_once_with("conv_123")
    get_artifact.assert_not_awaited()


def test_build_recurring_trigger_rejects_mixed_shape():
    with pytest.raises(ToolError, match="RECURRING triggers accept"):
        _build_trigger(
            tool_name="create_automation",
            trigger_kind="RECURRING",
            run_at="2026-06-05T13:00:00Z",
            schedule="0 * * * *",
            timezone="America/New_York",
            run_immediately=None,
            expires_at=None,
            event_config=None,
        )


def test_build_one_time_trigger_rejects_expiry():
    with pytest.raises(ToolError, match="ONE_TIME triggers only accept run_at"):
        _build_trigger(
            tool_name="create_automation",
            trigger_kind="ONE_TIME",
            run_at="2026-06-05T13:00:00Z",
            schedule=None,
            timezone=None,
            run_immediately=None,
            expires_at="2026-06-06T13:00:00Z",
            event_config=None,
        )


def test_build_one_time_trigger_rejects_invalid_run_at():
    with pytest.raises(ToolError, match="run_at must be an ISO datetime"):
        _build_trigger(
            tool_name="create_automation",
            trigger_kind="ONE_TIME",
            run_at="tomorrow",
            schedule=None,
            timezone=None,
            run_immediately=None,
            expires_at=None,
            event_config=None,
        )


def test_build_one_time_trigger_rejects_naive_run_at():
    with pytest.raises(ToolError, match="run_at must include a timezone"):
        _build_trigger(
            tool_name="create_automation",
            trigger_kind="ONE_TIME",
            run_at="2026-06-05T13:00:00",
            schedule=None,
            timezone=None,
            run_immediately=None,
            expires_at=None,
            event_config=None,
        )


def test_build_event_trigger_requires_exact_source_and_event_type():
    trigger = _build_trigger(
        tool_name="create_automation",
        trigger_kind="EVENT",
        run_at=None,
        schedule=None,
        timezone=None,
        run_immediately=None,
        expires_at="2026-06-06T13:00:00Z",
        event_config={
            "source": "slack",
            "eventType": "message_posted",
            "options": {"includeThreadReplies": True},
        },
    )

    assert trigger == {
        "kind": "EVENT",
        "eventConfig": {
            "source": "slack",
            "eventType": "message_posted",
            "options": {"includeThreadReplies": True},
        },
        "expiresAt": "2026-06-06T13:00:00Z",
    }


def test_build_event_trigger_rejects_nested_expires_at():
    with pytest.raises(ToolError, match="Use expires_at"):
        _build_trigger(
            tool_name="create_automation",
            trigger_kind="EVENT",
            run_at=None,
            schedule=None,
            timezone=None,
            run_immediately=None,
            expires_at=None,
            event_config={
                "source": "slack",
                "eventType": "message_posted",
                "expiresAt": "2026-06-06T13:00:00Z",
            },
        )


def test_build_event_trigger_rejects_nested_null_expires_at():
    with pytest.raises(ToolError, match="Use expires_at"):
        _build_trigger(
            tool_name="create_automation",
            trigger_kind="EVENT",
            run_at=None,
            schedule=None,
            timezone=None,
            run_immediately=None,
            expires_at=None,
            event_config={
                "source": "slack",
                "eventType": "message_posted",
                "expiresAt": None,
            },
        )


def test_build_event_trigger_rejects_run_immediately():
    with pytest.raises(ToolError, match="EVENT triggers only accept event_config and expires_at"):
        _build_trigger(
            tool_name="create_automation",
            trigger_kind="EVENT",
            run_at=None,
            schedule=None,
            timezone=None,
            run_immediately=True,
            expires_at=None,
            event_config={
                "source": "slack",
                "eventType": "message_posted",
            },
        )


def test_build_recurring_trigger_omits_optional_run_immediately_by_default():
    trigger = _build_trigger(
        tool_name="create_automation",
        trigger_kind="RECURRING",
        run_at=None,
        schedule="0 * * * *",
        timezone="America/New_York",
        run_immediately=None,
        expires_at=None,
        event_config=None,
    )

    assert trigger == {
        "kind": "RECURRING",
        "schedule": "0 * * * *",
        "timezone": "America/New_York",
    }


def test_build_recurring_trigger_rejects_loose_run_immediately():
    with pytest.raises(ToolError, match="run_immediately must be a boolean"):
        _build_trigger(
            tool_name="create_automation",
            trigger_kind="RECURRING",
            run_at=None,
            schedule="0 * * * *",
            timezone="America/New_York",
            run_immediately="yes",  # type: ignore[arg-type]
            expires_at=None,
            event_config=None,
        )


def test_build_agent_request_uses_shared_request_validation_and_payload_aliases():
    payload = _build_agent_request(
        tool_name="create_automation",
        instructions="Check whether anything new needs the user's attention.",
        title="Hourly check-in",
        selected_tools=[],
        tool_approval_policies=None,
        knowledge_bases=[],
        skills=[],
        artifacts=[],
        model=None,
        temperature=0.4,
        max_tokens=800,
        max_turns=5,
        enable_reflection=False,
        reasoning_effort="medium",
        verbose=True,
    )

    assert payload == {
        "instructions": "Check whether anything new needs the user's attention.",
        "title": "Hourly check-in",
        "selectedTools": [],
        "knowledgeBases": [],
        "skills": [],
        "artifacts": [],
        "temperature": 0.4,
        "maxTokens": 800,
        "maxTurns": 5,
        "enableReflection": False,
        "reasoningEffort": "medium",
        "verbose": True,
    }


def test_build_agent_request_supports_partial_update_without_instructions():
    payload = _build_agent_request(
        tool_name="update_automation",
        instructions=None,
        title="Updated title",
        selected_tools=["calendar.search"],
        tool_approval_policies=None,
        knowledge_bases=None,
        skills=None,
        artifacts=None,
        model="openai/gpt-5.4",
        temperature=None,
        max_tokens=None,
        max_turns=None,
        enable_reflection=None,
        reasoning_effort=None,
        verbose=None,
    )

    assert payload == {
        "title": "Updated title",
        "selectedTools": ["calendar.search"],
        "model": "openai/gpt-5.4",
    }


def test_build_agent_request_returns_none_without_agent_request_fields():
    payload = _build_agent_request(
        tool_name="update_automation",
        instructions=None,
        title=None,
        selected_tools=None,
        tool_approval_policies=None,
        knowledge_bases=None,
        skills=None,
        artifacts=None,
        model=None,
        temperature=None,
        max_tokens=None,
        max_turns=None,
        enable_reflection=None,
        reasoning_effort=None,
        verbose=None,
    )

    assert payload is None


def test_build_agent_request_rejects_loose_booleans():
    with pytest.raises(ToolError, match="enable_reflection"):
        _build_agent_request(
            tool_name="create_automation",
            instructions="Run later.",
            title=None,
            selected_tools=None,
            tool_approval_policies=None,
            knowledge_bases=None,
            skills=None,
            artifacts=None,
            model=None,
            temperature=None,
            max_tokens=None,
            max_turns=None,
            enable_reflection="true",  # type: ignore[arg-type]
            reasoning_effort=None,
            verbose=None,
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("temperature", "0.4", "temperature"),
        ("temperature", True, "temperature"),
        ("max_tokens", "800", "max_tokens"),
        ("max_turns", 5.0, "max_turns"),
    ],
)
def test_build_agent_request_rejects_numeric_coercion(field, value, message):
    kwargs = {
        "tool_name": "create_automation",
        "instructions": "Run later.",
        "title": None,
        "selected_tools": None,
        "tool_approval_policies": None,
        "knowledge_bases": None,
        "skills": None,
        "artifacts": None,
        "model": None,
        "temperature": None,
        "max_tokens": None,
        "max_turns": None,
        "enable_reflection": None,
        "reasoning_effort": None,
        "verbose": None,
    }
    kwargs[field] = value

    with pytest.raises(ToolError, match=message):
        _build_agent_request(**kwargs)


def test_artifact_id_from_automation_reads_backend_metadata():
    assert (
        _artifact_id_from_automation(
            {
                "metadata": {
                    "automation": {
                        "artifactId": "art_auto_123",
                    }
                }
            }
        )
        == "art_auto_123"
    )


def test_artifact_id_from_automation_rejects_padded_metadata_id():
    assert (
        _artifact_id_from_automation(
            {
                "metadata": {
                    "automation": {
                        "artifactId": " art_auto_123 ",
                    }
                }
            }
        )
        is None
    )


def test_is_generic_automation_journey_requires_generic_source_and_uuid():
    assert _is_generic_automation_journey(
        {"uuid": "journey-1", "metadata": {"automation_source": "agentflow_workflow"}}
    )
    assert not _is_generic_automation_journey(
        {"uuid": "journey-1", "metadata": {"automation_source": "agentflow_artifact"}}
    )
    assert not _is_generic_automation_journey({"metadata": {"automation_source": "agentflow_workflow"}})


def test_generic_automation_trigger_requires_canonical_key():
    assert _generic_automation_trigger([{"key": "other-trigger", "type": "SCHEDULE", "schedule": "0 9 * * *"}]) is None


def test_compact_automation_row_preserves_empty_last_run_at():
    row = _compact_automation_row(
        {
            "uuid": "journey-digest",
            "name": "Daily digest",
            "status": "ACTIVE",
            "metadata": {"automation_source": "agentflow_workflow"},
            "lastRunAt": "",
        },
        [
            {
                "key": "agent-automation-trigger",
                "type": "SCHEDULE",
                "triggerConfig": {"kind": "RECURRING"},
                "schedule": "0 9 * * *",
                "lastExecutedAt": "2026-07-04T13:00:00.000Z",
            }
        ],
    )

    assert row["last_run_at"] == ""


def test_automation_trigger_kind_uses_config_kind_without_guessing_schedule_type():
    assert _automation_trigger_kind({"type": "SCHEDULE", "triggerConfig": {"kind": "ONE_TIME"}}) == "ONE_TIME"
    assert _automation_trigger_kind({"type": "SCHEDULE"}) is None
    assert _automation_trigger_kind({"type": "EVENT"}) == "EVENT"


def test_automation_journey_uuid_schema_points_to_list_automations():
    for tool_name in (
        "get_automation",
        "update_automation",
        "launch_automation",
        "pause_automation",
        "resume_automation",
        "delete_automation",
        "run_automation_now",
    ):
        tool = tool_registry.get_tool(tool_name)
        description = tool.input_schema_openai["properties"]["journey_uuid"]["description"]

        assert "list_automations" in description


@pytest.mark.asyncio
async def test_list_automations_returns_compact_generic_rows(monkeypatch):
    trigger_fetch_calls = []

    async def list_journeys(*, tool_name: str):
        assert tool_name == "list_automations"
        return [
            {
                "uuid": "journey-digest",
                "name": "Daily digest",
                "status": "ACTIVE",
                "metadata": {
                    "automation_source": "agentflow_workflow",
                    "target": {"type": "conversation", "id": "conv_123"},
                },
                "lastRunAt": "2026-07-04T13:00:00.000Z",
            },
            {
                "uuid": "journey-artifact",
                "name": "Artifact automation",
                "status": "ACTIVE",
                "metadata": {"automation_source": "agentflow_artifact"},
            },
            {
                "uuid": "journey-event",
                "name": "Slack mention handler",
                "status": "PAUSED",
                "metadata": {"automation_source": "agentflow_workflow"},
                "lastRunAt": None,
            },
        ]

    async def list_triggers(journey_uuid: str, *, tool_name: str):
        trigger_fetch_calls.append((journey_uuid, tool_name))
        if journey_uuid == "journey-digest":
            return [
                {
                    "key": "agent-automation-trigger",
                    "type": "SCHEDULE",
                    "triggerConfig": {"kind": "RECURRING", "runImmediately": False},
                    "schedule": "0 9 * * *",
                    "timezone": "America/New_York",
                    "lastExecutedAt": "2026-07-04T13:00:00.000Z",
                }
            ]
        return [
            {
                "key": "agent-automation-trigger",
                "type": "EVENT",
                "triggerConfig": {
                    "kind": "EVENT",
                    "source": "slack",
                    "eventType": "agent_mentioned",
                },
                "schedule": None,
                "lastExecutedAt": None,
            }
        ]

    monkeypatch.setattr(automation_tools, "list_automation_journeys_via_api", list_journeys)
    monkeypatch.setattr(automation_tools, "list_automation_entry_triggers_via_api", list_triggers)

    result = await list_automations()

    assert trigger_fetch_calls == [
        ("journey-digest", "list_automations"),
        ("journey-event", "list_automations"),
    ]
    assert result == {
        "automations": [
            {
                "journey_uuid": "journey-digest",
                "name": "Daily digest",
                "trigger_kind": "RECURRING",
                "schedule": "0 9 * * *",
                "run_at": None,
                "status": "ACTIVE",
                "target": {"type": "conversation", "id": "conv_123"},
                "last_run_at": "2026-07-04T13:00:00.000Z",
            },
            {
                "journey_uuid": "journey-event",
                "name": "Slack mention handler",
                "trigger_kind": "EVENT",
                "schedule": None,
                "run_at": None,
                "status": "PAUSED",
                "target": "none",
                "last_run_at": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_automations_returns_partial_rows_when_trigger_fetch_fails(monkeypatch):
    async def list_journeys(*, tool_name: str):
        assert tool_name == "list_automations"
        return [
            {
                "uuid": "journey-digest",
                "name": "Daily digest",
                "status": "ACTIVE",
                "metadata": {"automation_source": "agentflow_workflow"},
                "lastRunAt": None,
            },
            {
                "uuid": "journey-event",
                "name": "Slack mention handler",
                "status": "PAUSED",
                "metadata": {"automation_source": "agentflow_workflow"},
                "lastRunAt": None,
            },
        ]

    async def list_triggers(journey_uuid: str, *, tool_name: str):
        assert tool_name == "list_automations"
        if journey_uuid == "journey-event":
            raise RuntimeError("upstream trigger lookup failed")
        return [
            {
                "key": "agent-automation-trigger",
                "type": "SCHEDULE",
                "triggerConfig": {"kind": "RECURRING"},
                "schedule": "0 9 * * *",
                "lastExecutedAt": "2026-07-04T13:00:00.000Z",
            }
        ]

    monkeypatch.setattr(automation_tools, "list_automation_journeys_via_api", list_journeys)
    monkeypatch.setattr(automation_tools, "list_automation_entry_triggers_via_api", list_triggers)

    result = await list_automations()

    assert result["automations"][0]["trigger_kind"] == "RECURRING"
    assert result["automations"][1] == {
        "journey_uuid": "journey-event",
        "name": "Slack mention handler",
        "trigger_kind": None,
        "schedule": None,
        "run_at": None,
        "status": "PAUSED",
        "target": "none",
        "last_run_at": None,
        "trigger_error": "upstream trigger lookup failed",
    }
    assert result["partial_failures"] == [{"journey_uuid": "journey-event", "error": "upstream trigger lookup failed"}]


@pytest.mark.asyncio
async def test_fetch_automation_trigger_lists_returns_error_for_malformed_journey_uuid(monkeypatch):
    async def list_triggers(_journey_uuid: str, *, tool_name: str):
        raise AssertionError("malformed journey uuid should not call trigger API")

    monkeypatch.setattr(automation_tools, "list_automation_entry_triggers_via_api", list_triggers)

    trigger_lists = await _fetch_automation_trigger_lists(
        [{"uuid": " journey-digest ", "metadata": {"automation_source": "agentflow_workflow"}}],
        tool_name="list_automations",
    )

    assert len(trigger_lists) == 1
    assert isinstance(trigger_lists[0], ToolError)


@pytest.mark.asyncio
async def test_fetch_automation_trigger_lists_caps_concurrency(monkeypatch):
    active_calls = 0
    max_active_calls = 0

    async def list_triggers(_journey_uuid: str, *, tool_name: str):
        nonlocal active_calls, max_active_calls
        assert tool_name == "list_automations"
        active_calls += 1
        max_active_calls = max(max_active_calls, active_calls)
        await asyncio.sleep(0.01)
        active_calls -= 1
        return []

    monkeypatch.setattr(automation_tools, "list_automation_entry_triggers_via_api", list_triggers)
    journeys = [
        {"uuid": f"journey-{index}", "metadata": {"automation_source": "agentflow_workflow"}} for index in range(12)
    ]

    trigger_lists = await _fetch_automation_trigger_lists(journeys, tool_name="list_automations")

    assert trigger_lists == [[] for _ in journeys]
    assert max_active_calls == automation_tools.AUTOMATION_TRIGGER_FETCH_CONCURRENCY


@pytest.mark.asyncio
async def test_get_automation_returns_full_detail(monkeypatch):
    async def get_journey(journey_uuid: str, *, tool_name: str):
        assert (journey_uuid, tool_name) == ("journey-digest", "get_automation")
        return {
            "uuid": "journey-digest",
            "name": "Daily digest",
            "objectType": "schedule",
            "workflowType": "AGENTIC_PLAYBOOK",
            "status": "ACTIVE",
            "activeVersion": 3,
            "metadata": {"automation_source": "agentflow_workflow"},
            "lastRunAt": None,
            "nodes": [{"key": "agent_chat"}],
            "edges": [{"uuid": "edge-1"}],
            "createdAt": "2026-07-01T12:00:00.000Z",
            "updatedAt": "2026-07-05T12:00:00.000Z",
        }

    async def list_triggers(journey_uuid: str, *, tool_name: str):
        assert (journey_uuid, tool_name) == ("journey-digest", "get_automation")
        return [
            {
                "key": "agent-automation-trigger",
                "type": "SCHEDULE",
                "triggerConfig": {"kind": "RECURRING"},
                "schedule": "0 9 * * *",
                "timezone": "America/New_York",
            }
        ]

    monkeypatch.setattr(automation_tools, "get_automation_journey_via_api", get_journey)
    monkeypatch.setattr(automation_tools, "list_automation_entry_triggers_via_api", list_triggers)

    result = await get_automation("journey-digest")

    assert result["automation"]["journey_uuid"] == "journey-digest"
    assert result["automation"]["schedule"] == "0 9 * * *"
    assert result["automation"]["route"] == "/agentic-playbooks/journey-digest"
    assert result["automation"]["active_version"] == 3
    assert result["automation"]["metadata"] == {"automation_source": "agentflow_workflow"}
    assert result["automation"]["triggers"] == [
        {
            "key": "agent-automation-trigger",
            "type": "SCHEDULE",
            "triggerConfig": {"kind": "RECURRING"},
            "schedule": "0 9 * * *",
            "timezone": "America/New_York",
        }
    ]
    assert result["automation"]["nodes"] == [{"key": "agent_chat"}]
    assert result["automation"]["edges"] == [{"uuid": "edge-1"}]
    assert result["automation"]["created_at"] == "2026-07-01T12:00:00.000Z"
    assert result["automation"]["updated_at"] == "2026-07-05T12:00:00.000Z"


@pytest.mark.asyncio
async def test_get_automation_rejects_non_generic_journey(monkeypatch):
    async def get_journey(_journey_uuid: str, *, tool_name: str):
        assert tool_name == "get_automation"
        return {"uuid": "journey-artifact", "metadata": {"automation_source": "agentflow_artifact"}}

    async def fail_list_triggers(*_args, **_kwargs):
        raise AssertionError("triggers should not load for non-generic journeys")

    monkeypatch.setattr(automation_tools, "get_automation_journey_via_api", get_journey)
    monkeypatch.setattr(automation_tools, "list_automation_entry_triggers_via_api", fail_list_triggers)

    with pytest.raises(ToolError, match="Automation was not found or is not accessible"):
        await get_automation("journey-artifact")


@pytest.mark.asyncio
async def test_update_attached_artifact_falls_back_to_backend_metadata_artifact_id(monkeypatch):
    update_calls = []

    async def update_artifact(**kwargs):
        update_calls.append(kwargs)

    monkeypatch.setattr(automation_tools, "update_automation_artifact", update_artifact)

    resolved_artifact_id = await _update_attached_artifact(
        artifact_id=None,
        call_id="call_123",
        operation="pause",
        automation={
            "journeyUuid": "journey_auto_123",
            "metadata": {"automation": {"artifactId": "art_auto_123"}},
        },
        tool_name="pause_automation",
    )

    assert resolved_artifact_id == "art_auto_123"
    assert update_calls == [
        {
            "artifact_id": "art_auto_123",
            "call_id": "call_123",
            "automation": {
                "journeyUuid": "journey_auto_123",
                "metadata": {"automation": {"artifactId": "art_auto_123"}},
            },
            "operation": "pause",
        }
    ]


@pytest.mark.asyncio
async def test_update_attached_artifact_noops_without_explicit_or_metadata_artifact_id(monkeypatch):
    update_calls = []

    async def update_artifact(**kwargs):
        update_calls.append(kwargs)

    monkeypatch.setattr(automation_tools, "update_automation_artifact", update_artifact)

    resolved_artifact_id = await _update_attached_artifact(
        artifact_id=None,
        call_id="call_123",
        operation="pause",
        automation={"journeyUuid": "journey_auto_123"},
        tool_name="pause_automation",
    )

    assert resolved_artifact_id is None
    assert update_calls == []


@pytest.mark.asyncio
async def test_update_attached_artifact_rejects_padded_explicit_artifact_id(monkeypatch):
    async def update_artifact(**_kwargs):
        raise AssertionError("artifact update should not run")

    monkeypatch.setattr(automation_tools, "update_automation_artifact", update_artifact)

    with pytest.raises(ToolError, match="artifact_id"):
        await _update_attached_artifact(
            artifact_id=" art_auto_123 ",
            call_id="call_123",
            operation="pause",
            automation={
                "journeyUuid": "journey_auto_123",
                "metadata": {"automation": {"artifactId": "art_auto_123"}},
            },
            tool_name="pause_automation",
        )


@pytest.mark.asyncio
async def test_persist_claimed_artifact_failure_deletes_created_automation_and_marks_claim_failed(monkeypatch):
    async def fail_update_artifact(**_kwargs):
        raise RuntimeError("artifact write failed")

    delete_calls = []
    failed_claims = []

    async def delete_created_automation(journey_uuid: str, *, tool_name: str):
        delete_calls.append((journey_uuid, tool_name))
        return {"automation": {"journeyUuid": journey_uuid, "deleted": True}}

    async def mark_claim_failed(*, artifact_id: str, error: str):
        failed_claims.append((artifact_id, error))
        return None

    monkeypatch.setattr(automation_tools, "update_automation_artifact", fail_update_artifact)
    monkeypatch.setattr(automation_tools, "delete_automation_via_api", delete_created_automation)
    monkeypatch.setattr(automation_tools, "mark_automation_artifact_creation_failed", mark_claim_failed)

    with pytest.raises(RuntimeError, match="artifact write failed"):
        await _persist_claimed_artifact_or_delete_automation(
            call_id="call_123",
            artifact_id="art_123",
            automation={"journeyUuid": "journey_auto_123"},
            tool_name="create_automation",
        )

    assert delete_calls == [("journey_auto_123", "create_automation")]
    assert failed_claims == [("art_123", "artifact write failed")]


@pytest.mark.asyncio
async def test_create_automation_recurring_flow_reaches_backend_without_retry(monkeypatch):
    create_calls = []
    persisted_calls = []

    async def get_no_existing_artifact(artifact_id: str):
        assert artifact_id == automation_tools.automation_artifact_id_for_call("conv_123", "call_create_1")
        return None

    async def claim_artifact_creation(**kwargs):
        assert kwargs["artifact_id"] == automation_tools.automation_artifact_id_for_call("conv_123", "call_create_1")
        return SimpleNamespace(id=kwargs["artifact_id"], content={}, state={}), True

    async def create_backend_automation(input_payload, *, tool_name: str):
        create_calls.append((input_payload, tool_name))
        return {
            "message": "Automation created",
            "automation": {
                "journeyUuid": "journey_auto_123",
                "name": input_payload["name"],
                "trigger": input_payload["trigger"],
            },
        }

    async def persist_artifact(**kwargs):
        persisted_calls.append(kwargs)
        return SimpleNamespace(id=kwargs["artifact_id"])

    monkeypatch.setattr(automation_tools, "get_automation_artifact", get_no_existing_artifact)
    monkeypatch.setattr(automation_tools, "claim_automation_artifact_creation", claim_artifact_creation)
    monkeypatch.setattr(automation_tools, "create_automation_via_api", create_backend_automation)
    monkeypatch.setattr(automation_tools, "update_automation_artifact", persist_artifact)

    result = await create_automation(
        name="Weekly renewal risk review",
        trigger_kind="RECURRING",
        instructions="Review renewal risk every Monday morning.",
        schedule="0 9 * * MON",
        timezone="America/New_York",
        runtime=_runtime(),
    )

    assert len(create_calls) == 1
    input_payload, tool_name = create_calls[0]
    assert tool_name == "create_automation"
    assert input_payload["trigger"] == {
        "kind": "RECURRING",
        "schedule": "0 9 * * MON",
        "timezone": "America/New_York",
    }
    assert input_payload["agentRequest"] == {"instructions": "Review renewal risk every Monday morning."}
    assert persisted_calls == [
        {
            "artifact_id": automation_tools.automation_artifact_id_for_call("conv_123", "call_create_1"),
            "call_id": "call_create_1",
            "automation": {
                "journeyUuid": "journey_auto_123",
                "name": "Weekly renewal risk review",
                "trigger": {
                    "kind": "RECURRING",
                    "schedule": "0 9 * * MON",
                    "timezone": "America/New_York",
                },
            },
            "operation": "create",
        }
    ]
    assert result == {
        "kind": "artifact_output",
        "message": "Automation created",
        "artifact_id": automation_tools.automation_artifact_id_for_call("conv_123", "call_create_1"),
        "artifact_type": "automation",
        "automation": {
            "journeyUuid": "journey_auto_123",
            "name": "Weekly renewal risk review",
            "trigger": {
                "kind": "RECURRING",
                "schedule": "0 9 * * MON",
                "timezone": "America/New_York",
            },
        },
    }


@pytest.mark.asyncio
async def test_create_automation_reuses_existing_artifact_for_same_tool_call(monkeypatch):
    existing = SimpleNamespace(
        id="art_existing",
        artifact_type="automation",
        content={"journeyUuid": "journey-123", "name": "Hourly check-in"},
        state={"sync_status": "synced"},
    )

    async def get_existing_artifact(artifact_id: str):
        assert artifact_id == automation_tools.automation_artifact_id_for_call("conv_123", "call_create_1")
        return existing

    async def fail_create_automation(*_args, **_kwargs):
        raise AssertionError("duplicate same-call create must not call the backend automation API")

    monkeypatch.setattr(automation_tools, "get_automation_artifact", get_existing_artifact)
    monkeypatch.setattr(automation_tools, "create_automation_via_api", fail_create_automation)

    result = await create_automation(
        name="Hourly check-in",
        trigger_kind="ONE_TIME",
        instructions="Check for updates.",
        run_at="2026-06-08T15:00:00Z",
        runtime=_runtime(),
    )

    assert result == {
        "kind": "artifact_output",
        "message": "Automation already created for this tool call",
        "artifact_id": "art_existing",
        "artifact_type": "automation",
        "automation": {"journeyUuid": "journey-123", "name": "Hourly check-in"},
    }


@pytest.mark.asyncio
async def test_create_automation_returns_in_progress_for_existing_creation_claim(monkeypatch):
    existing = SimpleNamespace(
        id="art_claim",
        artifact_type="automation",
        content={"name": "Hourly check-in", "status": "CREATING"},
        state={"sync_status": "syncing"},
    )

    async def get_existing_artifact(artifact_id: str):
        assert artifact_id == automation_tools.automation_artifact_id_for_call("conv_123", "call_create_1")
        return existing

    async def fail_create_automation(*_args, **_kwargs):
        raise AssertionError("duplicate same-call create must not call the backend automation API")

    monkeypatch.setattr(automation_tools, "get_automation_artifact", get_existing_artifact)
    monkeypatch.setattr(automation_tools, "create_automation_via_api", fail_create_automation)

    result = await create_automation(
        name="Hourly check-in",
        trigger_kind="ONE_TIME",
        instructions="Check for updates.",
        run_at="2026-06-08T15:00:00Z",
        runtime=_runtime(),
    )

    assert result == {
        "kind": "artifact_output",
        "message": "Automation creation already in progress for this tool call",
        "artifact_id": "art_claim",
        "artifact_type": "automation",
        "automation": {"name": "Hourly check-in", "status": "CREATING"},
    }
