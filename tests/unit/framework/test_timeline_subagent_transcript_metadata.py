"""Timeline forwarding of the parent↔sub-agent transcript metadata.

The client renders the child↔parent conversation inside a
sub-agent container by keying off ``metadata.message_kind``. TimelineBuilder
must forward the persisted transcript keys for both the child→parent
``agent_text`` part and the parent→child injected ``user`` part. These parts are
scoped under ``parent_call_id == <sub-agent call_id>`` so they nest inside that
sub-agent's container and never surface as root-level timeline rows.
"""

from datetime import datetime, timezone

import pytest

from agentflow_core.app.conversations import timeline_service
from agentflow_core.app.conversations.timeline_service import TimelineBuilder, _interaction_event_type
from agentflow_core.database.base import AGENT_REASONING_PART_TYPE, AGENT_TEXT_PART_TYPE, ConversationPartData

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
    display_metadata: dict[str, object] | None = None,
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
        display_metadata=display_metadata or {},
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


def test_hydrated_agent_reasoning_and_text_deltas_have_trace_display_names():
    parts = [
        _part(part_id="user_1", part_type="user", seq=1, content="Research ACME."),
        _part(
            part_id="root_text",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=2,
            content="Delegating.",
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
        _part(
            part_id="child_reasoning",
            part_type=AGENT_REASONING_PART_TYPE,
            seq=4,
            content="Checking account risk signals.",
            call_id=SUB_CALL_ID,
            parent_call_id=SUB_CALL_ID,
            root_call_id=ROOT_CALL_ID,
            extra_metadata={"trace_transcript": True, "trace_phase_name": "reasoning_output"},
        ),
        _part(
            part_id="child_text",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=5,
            content="The account has churn risk.",
            call_id=SUB_CALL_ID,
            parent_call_id=SUB_CALL_ID,
            root_call_id=ROOT_CALL_ID,
            display_metadata={"display_name": "Text output", "label": "Text output", "content_type": "text"},
            extra_metadata={"trace_transcript": True, "trace_phase_name": "text_output"},
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()
    events = _nested_events(messages)

    reasoning_delta = next(e for e in events if e.get("content") == "Checking account risk signals.")
    assert reasoning_delta["metadata"]["display_name"] == "Reasoning output"
    assert reasoning_delta["metadata"]["content_type"] == "reasoning"
    assert reasoning_delta["metadata"]["trace_phase_name"] == "reasoning_output"

    text_delta = next(e for e in events if e.get("content") == "The account has churn risk.")
    assert text_delta["metadata"]["display_name"] == "Text output"
    assert text_delta["metadata"]["content_type"] == "text"
    assert text_delta["metadata"]["trace_phase_name"] == "text_output"


def test_parent_agent_message_forwards_transcript_metadata():
    parts = _conversation_with_channel_parts()
    parts.append(
        _part(
            part_id="internal_child_notice",
            part_type="user",
            seq=6,
            content="Internal completion delivery",
            parent_call_id=SUB_CALL_ID,
            root_call_id=ROOT_CALL_ID,
            extra_metadata={"injected": True, "ui_hidden": True, "message_kind": "background_completion"},
        )
    )
    messages = TimelineBuilder(parts, metrics=[]).build()
    events = _nested_events(messages)
    assert not any(event.get("content") == "Internal completion delivery" for event in events)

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


@pytest.mark.parametrize(
    ("extra_metadata", "expected_payload"),
    [
        (
            {
                "interaction_event_type": "approval_required",
                "interaction_payload": {
                    "id": "approval_1",
                    "tool_name": "create_meeting",
                    "call_id": "inner_create_meeting_call",
                },
            },
            {
                "id": "approval_1",
                "tool_name": "create_meeting",
                "call_id": "inner_create_meeting_call",
            },
        ),
        (
            {
                "approval_event_type": "approval_required",
                "approval_payload": {
                    "id": "approval_legacy",
                    "tool_name": "create_meeting",
                    "call_id": "legacy_create_meeting_call",
                },
            },
            {
                "id": "approval_legacy",
                "tool_name": "create_meeting",
                "call_id": "legacy_create_meeting_call",
            },
        ),
    ],
)
def test_root_scoped_interaction_projection_replays_in_main_assistant_timeline(extra_metadata, expected_payload):
    parts = [
        _part(part_id="user_1", part_type="user", seq=1, content="Book the meeting."),
        _part(
            part_id="root_text",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=2,
            content="I found a clean opening and I'm booking it now.",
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
            tool_name="MeetingsAgent",
            status="running",
            input_data={"task": "Create meeting"},
        ),
        _part(
            part_id="approval_visible",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=4,
            content="",
            call_id=ROOT_CALL_ID,
            parent_call_id=ROOT_CALL_ID,
            root_call_id=ROOT_CALL_ID,
            extra_metadata=extra_metadata,
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()

    assistant = next(m for m in messages if m.get("role") == "assistant")
    approval = next(e for e in assistant["unifiedEvents"] if e.get("type") == "approval_required")
    assert approval["call_id"] == ROOT_CALL_ID
    assert approval["parent_call_id"] is None
    assert approval["root_call_id"] == ROOT_CALL_ID
    assert approval["content"] == expected_payload
    assert approval["metadata"]["show_prompt_to_user"] is True
    assert all(m.get("id") != "approval_visible" for m in messages)


@pytest.mark.parametrize(
    "event_type",
    ["approval_required", "question_required"],
)
@pytest.mark.parametrize("background", [False, True])
def test_pending_interaction_replays_before_root_transcript_exists(event_type, background):
    interaction_id = f"{event_type}_1"
    parts = [
        _part(part_id="user_1", part_type="user", seq=1, content="Continue when I respond."),
        _part(
            part_id="interaction_visible",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=2,
            content="",
            call_id=ROOT_CALL_ID,
            parent_call_id=ROOT_CALL_ID,
            root_call_id=ROOT_CALL_ID,
            extra_metadata={
                "interaction_event_type": event_type,
                "interaction_payload": {"id": interaction_id},
                "background": background,
            },
        ),
    ]

    builder = TimelineBuilder(parts, metrics=[])
    messages = builder.build()

    assert [message.get("role") for message in messages] == ["user", "assistant"]
    assistant = messages[-1]
    interaction = next(event for event in assistant["unifiedEvents"] if event.get("type") == event_type)
    assert interaction["call_id"] == ROOT_CALL_ID
    assert interaction["parent_call_id"] is None
    assert interaction["root_call_id"] == ROOT_CALL_ID
    assert interaction["content"] == {"id": interaction_id}
    assert interaction["metadata"]["show_prompt_to_user"] is True
    assert not any(event.get("type") == "end" for event in assistant["unifiedEvents"])
    assert assistant["content"] == ""
    assert assistant["feedback_part_id"] is None
    assert assistant["feedback_enabled"] is False
    assert assistant["request_user_part_id"] == "user_1"
    assert builder.visible_assistant_part_ids() == set()


def test_terminal_interaction_does_not_anchor_without_a_persisted_request():
    parts = [
        _part(part_id="user_1", part_type="user", seq=1, content="Continue when I respond."),
        _part(
            part_id="interaction_terminal",
            part_type=AGENT_TEXT_PART_TYPE,
            seq=2,
            content="",
            call_id=ROOT_CALL_ID,
            parent_call_id=ROOT_CALL_ID,
            root_call_id=ROOT_CALL_ID,
            extra_metadata={
                "interaction_event_type": "approval_approved",
                "interaction_payload": {"id": "approval_1"},
            },
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()

    assert [message.get("role") for message in messages] == ["user"]


def test_interaction_event_type_warns_for_malformed_metadata(monkeypatch):
    warnings: list[dict[str, object]] = []

    def _warning(message: str, **kwargs: object) -> None:
        warnings.append({"message": message, **kwargs})

    monkeypatch.setattr(timeline_service.logger, "warning", _warning)

    part = _part(
        part_id="approval_visible",
        part_type=AGENT_TEXT_PART_TYPE,
        seq=4,
        call_id=ROOT_CALL_ID,
        parent_call_id=ROOT_CALL_ID,
        root_call_id=ROOT_CALL_ID,
    )

    assert _interaction_event_type(["not", "metadata"], part=part) is None  # type: ignore[arg-type]

    assert warnings == [
        {
            "message": "Timeline interaction projection metadata is malformed",
            "event": "timeline.interaction_projection_metadata_malformed",
            "data": {
                "conversation_id": "conv_transcript_metadata",
                "part_id": "approval_visible",
                "call_id": ROOT_CALL_ID,
                "parent_call_id": ROOT_CALL_ID,
                "root_call_id": ROOT_CALL_ID,
                "seq": 4,
                "metadata_type": "list",
            },
        }
    ]


def test_interaction_event_type_warns_for_projection_without_type(monkeypatch):
    warnings: list[dict[str, object]] = []

    def _warning(message: str, **kwargs: object) -> None:
        warnings.append({"message": message, **kwargs})

    monkeypatch.setattr(timeline_service.logger, "warning", _warning)

    part = _part(
        part_id="approval_visible",
        part_type=AGENT_TEXT_PART_TYPE,
        seq=4,
        call_id=ROOT_CALL_ID,
        parent_call_id=ROOT_CALL_ID,
        root_call_id=ROOT_CALL_ID,
    )

    assert _interaction_event_type({"interaction_payload": {"id": "approval_1"}}, part=part) is None
    assert _interaction_event_type({}, part=part) is None

    assert warnings == [
        {
            "message": "Timeline interaction projection metadata is missing an event type",
            "event": "timeline.interaction_projection_event_type_missing",
            "data": {
                "conversation_id": "conv_transcript_metadata",
                "part_id": "approval_visible",
                "call_id": ROOT_CALL_ID,
                "parent_call_id": ROOT_CALL_ID,
                "root_call_id": ROOT_CALL_ID,
                "seq": 4,
                "metadata_keys": ["interaction_payload"],
            },
        }
    ]
