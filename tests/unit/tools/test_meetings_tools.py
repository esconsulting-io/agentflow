"""Unit coverage for tools.meetings.meetings_tools.create_meeting.

Covers the attachment passthrough that bridges
``draft_meeting_invite.content.attachments`` (materialized to ``file_id``
by the streaming middleware) into the GraphQL ``NewMeetingInput.attachments``
field. The tool's snake_case ``file_id`` keys map to the GraphQL schema's
camelCase ``fileId`` keys; entries without a ``file_id`` are filtered out
defensively.
"""

import pytest

from tools.meetings import meetings_tools


@pytest.mark.asyncio
async def test_create_meeting_passes_attachments_to_graphql_input(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {"newMeeting": {"meeting": {"uuid": "m_1", "name": "Sync"}}}

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        startDateTime="2026-05-04T15:00:00Z",
        endDateTime="2026-05-04T15:30:00Z",
        attachments=[
            {"file_id": "file_abc", "name": "Q1 Plan.pdf"},
            {"file_id": "file_def", "name": "Roadmap.docx"},
        ],
    )

    assert captured["operation_name"] == "NewMeeting"
    assert captured["kwargs"]["tool_name"] == "create_meeting"
    input_payload = captured["variables"]["input"]
    assert input_payload["attachments"] == [
        {"fileId": "file_abc", "name": "Q1 Plan.pdf"},
        {"fileId": "file_def", "name": "Roadmap.docx"},
    ]


@pytest.mark.asyncio
async def test_create_meeting_skips_malformed_attachments(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {"newMeeting": {"meeting": {"uuid": "m_2", "name": "Sync"}}}

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        startDateTime="2026-05-04T15:00:00Z",
        endDateTime="2026-05-04T15:30:00Z",
        attachments=[
            {"file_id": "file_ok", "name": "Real.pdf"},
            {"name": "no-file-id.pdf"},  # missing file_id
            {"file_id": "", "name": "empty-file-id.pdf"},  # empty file_id
            "not-a-dict",  # wrong shape
            {"file_id": "file_ok2"},  # name optional
        ],
    )

    input_payload = captured["variables"]["input"]
    assert input_payload["attachments"] == [
        {"fileId": "file_ok", "name": "Real.pdf"},
        {"fileId": "file_ok2", "name": None},
    ]


@pytest.mark.asyncio
async def test_create_meeting_omits_attachments_when_none(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {"newMeeting": {"meeting": {"uuid": "m_3", "name": "Sync"}}}

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        startDateTime="2026-05-04T15:00:00Z",
        endDateTime="2026-05-04T15:30:00Z",
    )

    assert "attachments" not in captured["variables"]["input"]


@pytest.mark.asyncio
async def test_create_meeting_omits_attachments_when_empty_list(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {"newMeeting": {"meeting": {"uuid": "m_4", "name": "Sync"}}}

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        startDateTime="2026-05-04T15:00:00Z",
        endDateTime="2026-05-04T15:30:00Z",
        attachments=[],
    )

    assert "attachments" not in captured["variables"]["input"]


@pytest.mark.asyncio
async def test_create_meeting_omits_attachments_when_all_malformed(monkeypatch):
    """All-malformed-entries collapses to no ``attachments`` key, not an empty list."""

    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {"newMeeting": {"meeting": {"uuid": "m_5", "name": "Sync"}}}

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        startDateTime="2026-05-04T15:00:00Z",
        endDateTime="2026-05-04T15:30:00Z",
        attachments=[{"name": "no-id"}, "string-entry", None],  # type: ignore[list-item]
    )

    assert "attachments" not in captured["variables"]["input"]
