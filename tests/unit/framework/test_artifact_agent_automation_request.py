from __future__ import annotations

import pytest

from app.endpoints import _artifact_agent_automation
from app.endpoints._artifact_agent_automation import (
    CreateAgentAutomationFromArtifactRequest,
    ToggleAgentAutomationActiveRequest,
    _automation_backend_payload,
    _automation_state_update,
)

pytestmark = [pytest.mark.unit]


def test_agent_automation_request_preserves_exact_required_fields_and_optional_lists():
    body = CreateAgentAutomationFromArtifactRequest(
        name="Morning brief",
        instructions="Summarize my day.",
        schedule="0 8 * * 1-5",
        timezone="America/New_York",
        selectedTools=["calendar.search", "records.search"],
    )

    assert body.name == "Morning brief"
    assert body.instructions == "Summarize my day."
    assert body.schedule == "0 8 * * 1-5"
    assert body.timezone == "America/New_York"
    assert body.run_immediately is False
    assert body.selected_tools == ["calendar.search", "records.search"]


def test_agent_automation_request_rejects_blank_required_fields():
    with pytest.raises(ValueError, match="name"):
        CreateAgentAutomationFromArtifactRequest(
            name=" ",
            instructions="Summarize my day.",
            schedule="0 8 * * 1-5",
            timezone="America/New_York",
        )

    with pytest.raises(ValueError, match="instructions"):
        CreateAgentAutomationFromArtifactRequest(
            name="Morning brief",
            instructions=" ",
            schedule="0 8 * * 1-5",
            timezone="America/New_York",
        )


def test_agent_automation_request_rejects_padded_required_fields():
    for field, value in {
        "name": " Morning brief",
        "instructions": "Summarize my day. ",
        "schedule": " 0 8 * * 1-5",
        "timezone": "America/New_York ",
    }.items():
        payload = {
            "name": "Morning brief",
            "instructions": "Summarize my day.",
            "schedule": "0 8 * * 1-5",
            "timezone": "America/New_York",
            field: value,
        }
        with pytest.raises(ValueError, match=field):
            CreateAgentAutomationFromArtifactRequest(**payload)


def test_agent_automation_request_rejects_unknown_timezone_and_extra_fields():
    with pytest.raises(ValueError, match="IANA timezone"):
        CreateAgentAutomationFromArtifactRequest(
            name="Morning brief",
            instructions="Summarize my day.",
            schedule="0 8 * * 1-5",
            timezone="Mars/Base",
        )

    with pytest.raises(ValueError, match="extra_forbidden"):
        CreateAgentAutomationFromArtifactRequest(
            name="Morning brief",
            instructions="Summarize my day.",
            schedule="0 8 * * 1-5",
            timezone="America/New_York",
            unexpected=True,
        )


def test_agent_automation_request_preserves_empty_optional_lists():
    body = CreateAgentAutomationFromArtifactRequest(
        name="Morning brief",
        instructions="Summarize my day.",
        schedule="0 8 * * 1-5",
        timezone="America/New_York",
        selectedTools=[],
    )

    assert body.selected_tools == []


def test_agent_automation_request_rejects_malformed_selected_tools():
    with pytest.raises(ValueError, match="selected_tools"):
        CreateAgentAutomationFromArtifactRequest(
            name="Morning brief",
            instructions="Summarize my day.",
            schedule="0 8 * * 1-5",
            timezone="America/New_York",
            selectedTools=["calendar.search", 123],
        )


def test_agent_automation_request_rejects_whitespace_in_optional_lists():
    with pytest.raises(ValueError, match="selected_tools"):
        CreateAgentAutomationFromArtifactRequest(
            name="Morning brief",
            instructions="Summarize my day.",
            schedule="0 8 * * 1-5",
            timezone="America/New_York",
            selectedTools=[" records.search "],
        )

    with pytest.raises(ValueError, match="selected_tools"):
        CreateAgentAutomationFromArtifactRequest(
            name="Morning brief",
            instructions="Summarize my day.",
            schedule="0 8 * * 1-5",
            timezone="America/New_York",
            selectedTools=[""],
        )


def test_agent_automation_request_rejects_loose_boolean_and_numeric_values():
    with pytest.raises(ValueError, match="runImmediately"):
        CreateAgentAutomationFromArtifactRequest(
            name="Morning brief",
            instructions="Summarize my day.",
            schedule="0 8 * * 1-5",
            timezone="America/New_York",
            runImmediately="true",
        )

    with pytest.raises(ValueError, match="maxTokens"):
        CreateAgentAutomationFromArtifactRequest(
            name="Morning brief",
            instructions="Summarize my day.",
            schedule="0 8 * * 1-5",
            timezone="America/New_York",
            maxTokens="1024",
        )

    with pytest.raises(ValueError, match="active"):
        ToggleAgentAutomationActiveRequest(active="false")

    with pytest.raises(ValueError, match="extra_forbidden"):
        ToggleAgentAutomationActiveRequest(active=True, unexpected=True)


def test_agent_automation_backend_allows_empty_display_message_without_losing_state_update():
    payload = _automation_backend_payload(
        {
            "success": True,
            "message": "",
            "journeyUuid": "journey_123",
            "active": True,
            "activeVersion": 2,
        }
    )

    assert _automation_state_update(payload)["automation_id"] == "journey_123"


async def test_agent_automation_creation_cleanup_is_best_effort(monkeypatch: pytest.MonkeyPatch):
    async def _raise_persistence_error(*_args: object, **_kwargs: object):
        raise ValueError("database write failed")

    monkeypatch.setattr(
        _artifact_agent_automation.ArtifactService,
        "update_artifact_state_if_matches",
        _raise_persistence_error,
    )

    await _artifact_agent_automation._clear_creation_started(
        "art_auto_cleanup",
        "2026-03-07T12:00:00+00:00",
    )
