"""Timeline forwarding of the parent↔sub-agent transcript metadata.

The frontend (snc-spa PR #2143) renders the child↔parent conversation inside a
sub-agent container by keying off ``metadata.message_kind``. TimelineBuilder
must forward the persisted transcript keys for both the child→parent
``agent_text`` part and the parent→child injected ``user`` part. These parts are
scoped under ``parent_call_id == <sub-agent call_id>`` so they nest inside that
sub-agent's container and never surface as root-level timeline rows.
"""

from datetime import datetime, timezone

import pytest

from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from framework.services.timeline_service import TimelineBuilder

pytestmark = [pytest.mark.unit]

ROOT_CALL_ID = "root_call"
SUB_CALL_ID = "sub_call_1"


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
    input_data: dict[str, object] | None = None,
    extra_metadata: dict[str, object] | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_transcript_metadata",
        part_type=part_type,
        seq=seq,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        tool_name=tool_name,
        status=status,
        input_data=input_data,
        started_at=datetime(2026, 6, 15, 12, 0, seq, tzinfo=timezone.utc),
        extra_metadata=extra_metadata or {},
    )


def _conversation_with_channel_parts() -> list[ConversationPartData]:
    return [
        _part(part_id="user_1", part_type="user", seq=1, content="Research ACME."),
        _part(
            part_id="root_text",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=2,
            content="Delegating to ResearchAgent.",
            call_id=ROOT_CALL_ID,
            root_call_id=ROOT_CALL_ID,
        ),
        _part(
            part_id="sub_call",
            part_type="sub_agent_request",
            seq=3,
            call_id=SUB_CALL_ID,
            parent_call_id=ROOT_CALL_ID,
            root_call_id=ROOT_CALL_ID,
            tool_name="ResearchAgent",
            status="completed",
            input_data={"task": "Research ACME."},
        ),
        # Child→parent message persisted inside the sub-agent's container scope.
        _part(
            part_id="child_msg",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=4,
            content="Heads up: the account is churning.",
            call_id=SUB_CALL_ID,
            parent_call_id=SUB_CALL_ID,
            root_call_id=ROOT_CALL_ID,
            extra_metadata={
                "message_kind": "child_agent_message",
                "source": "sub_agent",
                "message_direction": "to_parent",
                "message_mode": "send_and_continue",
                "sub_agent_name": "ResearchAgent",
            },
        ),
        # Parent→child reply persisted inside the sub-agent's container scope.
        _part(
            part_id="parent_reply",
            part_type="user",
            seq=5,
            content="Prioritize the renewal risk.",
            call_id=SUB_CALL_ID,
            parent_call_id=SUB_CALL_ID,
            root_call_id=ROOT_CALL_ID,
            extra_metadata={
                "injected": True,
                "message_kind": "parent_agent_message",
                "source": "parent_agent",
                "source_agent_name": "MainAgent",
                "message_mode": "reply",
            },
        ),
    ]


def _nested_events(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for message in messages:
        unified = message.get("unifiedEvents")
        if isinstance(unified, list):
            events.extend(unified)
    return events


def test_child_agent_message_forwards_transcript_metadata():
    messages = TimelineBuilder(_conversation_with_channel_parts(), metrics=[]).build()
    events = _nested_events(messages)

    child_delta = next(
        e for e in events if e.get("type") == "delta" and e.get("content") == "Heads up: the account is churning."
    )
    metadata = child_delta["metadata"]
    assert metadata["message_kind"] == "child_agent_message"
    assert metadata["message_direction"] == "to_parent"
    assert metadata["message_mode"] == "send_and_continue"
    assert metadata["sub_agent_name"] == "ResearchAgent"
    assert metadata["source"] == "sub_agent"


def test_parent_agent_message_forwards_transcript_metadata():
    messages = TimelineBuilder(_conversation_with_channel_parts(), metrics=[]).build()
    events = _nested_events(messages)

    parent_reply = next(
        e for e in events if e.get("role") == "injected_user" and e.get("content") == "Prioritize the renewal risk."
    )
    metadata = parent_reply["metadata"]
    assert metadata["message_kind"] == "parent_agent_message"
    assert metadata["message_mode"] == "reply"
    # The pre-existing injected metadata stays intact.
    assert metadata["source"] == "parent_agent"
    assert metadata["source_agent_name"] == "MainAgent"
    assert metadata["injected"] is True


def test_channel_parts_do_not_appear_as_root_timeline_rows():
    messages = TimelineBuilder(_conversation_with_channel_parts(), metrics=[]).build()

    # The nested channel parts carry parent_call_id, so they stay inside the
    # sub-agent container and are never promoted to a top-level timeline row.
    assert all(m.get("id") != "child_msg" for m in messages)
    assert all(m.get("id") != "parent_reply" for m in messages)
    assert not any(m.get("role") == "injected_user" for m in messages)
