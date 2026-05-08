from __future__ import annotations

import pytest

from app.endpoints._artifact_agent_automation import CreateAgentAutomationFromArtifactRequest

pytestmark = [pytest.mark.unit]


def test_agent_automation_request_strips_required_fields_and_empty_tool_lists():
    body = CreateAgentAutomationFromArtifactRequest(
        name="  Morning brief  ",
        instructions="\nSummarize my day.\n",
        schedule="  0 8 * * 1-5  ",
        timezone="  America/New_York  ",
        selectedTools=["  ", "calendar.search", " records.search "],
    )

    assert body.name == "Morning brief"
    assert body.instructions == "Summarize my day."
    assert body.schedule == "0 8 * * 1-5"
    assert body.timezone == "America/New_York"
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


def test_agent_automation_request_omits_empty_optional_lists():
    body = CreateAgentAutomationFromArtifactRequest(
        name="Morning brief",
        instructions="Summarize my day.",
        schedule="0 8 * * 1-5",
        timezone="America/New_York",
        selectedTools=[],
    )

    assert body.selected_tools is None


def test_agent_automation_request_rejects_malformed_selected_tools():
    with pytest.raises(ValueError, match="selected_tools"):
        CreateAgentAutomationFromArtifactRequest(
            name="Morning brief",
            instructions="Summarize my day.",
            schedule="0 8 * * 1-5",
            timezone="America/New_York",
            selectedTools=["calendar.search", 123],
        )
