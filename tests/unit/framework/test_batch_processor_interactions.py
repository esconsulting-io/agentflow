from __future__ import annotations

import pytest

from framework.batch import processor
from framework.models.executable import Event, EventType

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_background_sub_agent_interaction_projects_marker_without_duplicate_part(monkeypatch: pytest.MonkeyPatch):
    projected = []
    persisted = []

    async def _sync_background_interaction_marker(**kwargs):
        projected.append(kwargs)

    async def _persist_background_interaction_event(**kwargs):
        persisted.append(kwargs)

    async def _runner():
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id="call-1",
            content={"id": "approval-1", "tool_name": "send_email"},
        )

    monkeypatch.setattr(processor, "_sync_background_interaction_marker", _sync_background_interaction_marker)
    monkeypatch.setattr(processor, "_persist_background_interaction_event", _persist_background_interaction_event)

    await processor._consume_background_runner_events(
        runner=_runner(),
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="sub-agent",
    )

    assert persisted == []
    assert len(projected) == 1
    assert projected[0]["role"] == "sub-agent"


async def test_background_tool_interaction_still_persists_event_and_marker(monkeypatch: pytest.MonkeyPatch):
    persisted = []

    async def _persist_background_interaction_event(**kwargs):
        persisted.append(kwargs)

    async def _runner():
        yield Event(
            type=EventType.QUESTION_REQUIRED,
            call_id="call-1",
            content={"id": "question-1", "question": "Need input?"},
        )

    monkeypatch.setattr(processor, "_persist_background_interaction_event", _persist_background_interaction_event)

    await processor._consume_background_runner_events(
        runner=_runner(),
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="tool",
    )

    assert len(persisted) == 1
    assert persisted[0]["role"] == "tool"
