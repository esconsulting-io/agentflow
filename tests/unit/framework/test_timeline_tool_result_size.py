"""Public timeline projection for uncached tool results."""

from datetime import datetime, timezone
import json

import pytest

from framework.database.base import ConversationPartData
from framework.services.timeline_service import TimelineBuilder
from framework.tools.tool import MAX_TOOL_EVENT_CONTENT_CHARS

pytestmark = [pytest.mark.unit]


def test_uncached_oversized_tool_output_is_bounded_in_timeline_without_mutating_storage():
    """Reloading a settled tool result must stay within the live event size contract."""
    now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
    output = {"payload": "x" * (MAX_TOOL_EVENT_CONTENT_CHARS * 3)}
    parts = [
        ConversationPartData(
            id="user-1",
            conversation_id="conversation-1",
            part_type="user",
            seq=1,
            content="Fetch a large payload",
        ),
        ConversationPartData(
            id="agent-1",
            conversation_id="conversation-1",
            part_type="agent_text",
            seq=2,
            content="",
            call_id="root-call",
            root_call_id="root-call",
            status="completed",
        ),
        ConversationPartData(
            id="request-1",
            conversation_id="conversation-1",
            part_type="tool_request",
            seq=3,
            call_id="tool-call",
            parent_call_id="root-call",
            root_call_id="root-call",
            tool_name="large_fetch",
            input_data={},
        ),
        ConversationPartData(
            id="response-1",
            conversation_id="conversation-1",
            part_type="tool_response",
            seq=4,
            call_id="tool-call",
            parent_call_id="root-call",
            root_call_id="root-call",
            tool_name="large_fetch",
            output_data=output,
            status="completed",
            started_at=now,
            completed_at=now,
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()
    end_event = next(
        event
        for message in messages
        for event in message.get("unifiedEvents", [])
        if event.get("type") == "end" and event.get("call_id") == "tool-call"
    )

    result = end_event["content"]["result"]
    assert result["truncated"] is True
    assert result["omitted_chars"] > 0
    assert not hasattr(result, "_unbounded_tool_result")
    assert len(json.dumps(end_event["content"], separators=(",", ":"))) < len(json.dumps(output))
    assert parts[-1].output_data == output
