from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from framework.exceptions import ToolError
from tools.automation import automation_tools
from tools.automation.automation_tools import (
    _artifact_id_from_automation,
    _build_agent_request,
    _build_trigger,
    _existing_create_result,
    _metadata_update_for_current_conversation,
    _persist_claimed_artifact_or_delete_automation,
    _update_attached_artifact,
    _validate_create_shape,
    _validate_update_shape,
    create_automation,
)

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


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
        "enable_planning": None,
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
        enable_planning=True,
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
        "enablePlanning": True,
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
        enable_planning=None,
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
        enable_planning=None,
        enable_reflection=None,
        reasoning_effort=None,
        verbose=None,
    )

    assert payload is None


def test_build_agent_request_rejects_loose_booleans():
    with pytest.raises(ToolError, match="enable_planning"):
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
            enable_planning="true",  # type: ignore[arg-type]
            enable_reflection=None,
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
        "enable_planning": None,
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
        conversation_id="conv_123",
        call_id="call_create_1",
    )

    assert result == {
        "message": "Automation already created for this tool call",
        "artifact_id": "art_existing",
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
        conversation_id="conv_123",
        call_id="call_create_1",
    )

    assert result == {
        "message": "Automation creation already in progress for this tool call",
        "artifact_id": "art_claim",
        "automation": {"name": "Hourly check-in", "status": "CREATING"},
    }
