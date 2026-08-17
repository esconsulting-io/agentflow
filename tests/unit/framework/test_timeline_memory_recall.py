"""Timeline projection for persisted memory-recall metadata."""

from datetime import datetime, timezone

import pytest

from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from framework.services.timeline_service import TimelineBuilder

pytestmark = [pytest.mark.unit]
RECALL_OWNER_USER_ID = "auth0|memory-owner"


def _part(
    *,
    part_id: str,
    part_type: str,
    seq: int,
    content: str | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    tool_name: str | None = None,
    status: str | None = None,
    turn_metadata: dict | None = None,
    extra_metadata: dict | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv-memory-recall",
        part_type=part_type,
        seq=seq,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        tool_name=tool_name,
        status=status,
        started_at=datetime(2026, 7, 21, 12, 0, seq, tzinfo=timezone.utc),
        enrichment_data=turn_metadata,
        extra_metadata=extra_metadata or {},
    )


def _recall_metadata() -> dict:
    return {
        "archival_recall": {
            "owner_user_id": RECALL_OWNER_USER_ID,
            "count": 2,
            "memories": [
                {"id": "m1", "content": "Prefers concise answers.", "source_conversation_id": "conv-old"},
                {"id": "m2", "content": "Acme renews in September.", "source_conversation_id": None},
            ],
        }
    }


@pytest.mark.parametrize(
    "extra_metadata",
    [{}, {"ui_hidden": True, "fully_hidden": True}],
    ids=["visible", "fully-hidden"],
)
def test_root_turn_projects_memory_recall_into_unified_events(extra_metadata):
    parts = [
        _part(
            part_id="user-1",
            part_type="user",
            seq=1,
            content="What should I know?",
            turn_metadata=_recall_metadata(),
            extra_metadata=extra_metadata,
        ),
        _part(
            part_id="assistant-1",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=2,
            content="Here is the answer.",
            call_id="root-call",
            root_call_id="root-call",
        ),
        _part(
            part_id="assistant-2",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=3,
            content="One more detail.",
            call_id="root-call",
            root_call_id="root-call",
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[], memory_recall_viewer_user_id=RECALL_OWNER_USER_ID).build()
    assistant = next(message for message in messages if message.get("role") == "assistant")
    if extra_metadata:
        assert all(message.get("id") != "user-1" for message in messages)
    recall = next(
        event
        for event in assistant["unifiedEvents"]
        if event.get("metadata", {}).get("content_type") == "memory_recall"
    )

    assert recall["call_id"] == "root-call"
    assert recall["parent_call_id"] is None
    assert recall["metadata"] == {"content_type": "memory_recall", "show_in_timeline": True}
    assert [event["seq"] for event in assistant["unifiedEvents"][:2]] == [0, 1]
    assert recall["content"] == {
        "count": 2,
        "memories": _recall_metadata()["archival_recall"]["memories"],
    }


def test_nested_turn_projects_memory_recall_inside_sub_agent_container():
    parts = [
        _part(part_id="user-1", part_type="user", seq=1, content="Research Acme."),
        _part(
            part_id="assistant-1",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=2,
            content="Delegating.",
            call_id="root-call",
            root_call_id="root-call",
        ),
        _part(
            part_id="sub-call",
            part_type="sub_agent_request",
            seq=3,
            call_id="sub-call",
            parent_call_id="root-call",
            root_call_id="root-call",
            tool_name="ResearchAgent",
            status="completed",
        ),
        _part(
            part_id="sub-user",
            part_type="user",
            seq=4,
            content="Research Acme.",
            parent_call_id="sub-call",
            root_call_id="root-call",
            turn_metadata=_recall_metadata(),
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[], memory_recall_viewer_user_id=RECALL_OWNER_USER_ID).build()
    assistant = next(message for message in messages if message.get("role") == "assistant")
    recall = next(
        event
        for event in assistant["unifiedEvents"]
        if event.get("metadata", {}).get("content_type") == "memory_recall"
    )

    assert recall["call_id"] == "sub-call"
    assert recall["parent_call_id"] == "root-call"
    assert recall["root_call_id"] == "root-call"


def test_memory_recall_is_hidden_from_a_different_conversation_viewer():
    parts = [
        _part(
            part_id="user-1",
            part_type="user",
            seq=1,
            content="What should I know?",
            turn_metadata=_recall_metadata(),
        ),
        _part(
            part_id="assistant-1",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=2,
            content="Here is the answer.",
            call_id="root-call",
            root_call_id="root-call",
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[], memory_recall_viewer_user_id="auth0|shared-viewer").build()
    assistant = next(message for message in messages if message.get("role") == "assistant")

    assert all(event.get("metadata", {}).get("content_type") != "memory_recall" for event in assistant["unifiedEvents"])
