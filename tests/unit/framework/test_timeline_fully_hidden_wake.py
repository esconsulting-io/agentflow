"""Child input receipts remain internal; unrelated system events retain their visible chips."""

from datetime import datetime, timezone

import pytest

from agentflow_core.app.conversations.timeline_service import TimelineBuilder
from agentflow_core.batch.child_notice_receipts import child_notice_metadata
from agentflow_core.database.base import ConversationPartData


def _part(
    *,
    part_id: str,
    part_type: str,
    seq: int,
    content: str | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    extra_metadata: dict[str, object] | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_fully_hidden",
        part_type=part_type,
        seq=seq,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        started_at=datetime(2026, 6, 15, 12, 0, seq, tzinfo=timezone.utc),
        extra_metadata=extra_metadata or {},
    )


def test_fully_hidden_interim_wake_seed_produces_no_timeline_row():
    """The interim wake seed (fully_hidden=True) yields no event chip, while the
    child-scope message still exists for the sub-agent container."""
    parts = [
        _part(part_id="user_1", part_type="user", seq=1, content="Research ACME."),
        _part(
            part_id="root_call",
            part_type="agent_text",
            seq=2,
            content="On it.",
            call_id="root_call",
            root_call_id="root_call",
        ),
        # The child→parent message persisted inside the sub-agent's container scope.
        _part(
            part_id="childmsg_1",
            part_type="agent_text",
            seq=3,
            content="Heads up: the account is churning.",
            call_id="sub_call_1",
            parent_call_id="sub_call_1",
            root_call_id="root_call",
            extra_metadata={"message_kind": "child_agent_message", "message_direction": "to_parent"},
        ),
        # The interim wake seed: root-scope ui_hidden user part, fully hidden.
        _part(
            part_id="msg_childmsg_sub_agent_sub_call_1_3",
            part_type="user",
            seq=4,
            content="The ResearchAgent sub-agent sent you a message ...",
            extra_metadata={
                "ui_hidden": True,
                "fully_hidden": True,
                "trigger_type": "background_sub_agent_message",
                "trigger_display": "ResearchAgent sent a message",
            },
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()

    # No event chip for the interim wake.
    event_rows = [m for m in messages if m.get("role") == "event"]
    assert event_rows == []
    # The wake seed contributes no row at all (neither as a user message nor event).
    assert all(m.get("id") != "msg_childmsg_sub_agent_sub_call_1_3" for m in messages)


@pytest.mark.parametrize("child_receipt", [False, True], ids=["ordinary-event", "child-receipt"])
def test_system_seed_visibility_preserves_the_answer(child_receipt):
    metadata = {
        "ui_hidden": True,
        "trigger_type": "automation_run",
        "trigger_display": "Automation started",
        "trigger_link": {"url": "https://example.com/source", "label": "Open source"},
    }
    if child_receipt:
        metadata = child_notice_metadata(
            trigger_type="background_sub_agent",
            trigger_display="Default Sub-Agent completed",
            source={"task_id": "sub_agent_task", "child_call_id": "child_call"},
        )
    parts = [
        _part(part_id="user_1", part_type="user", seq=1, content="Research ACME."),
        _part(
            part_id="msg_bg_sub_agent_sub_call_1",
            part_type="user",
            seq=2,
            content="The background task completed ...",
            extra_metadata=metadata,
        ),
        _part(
            part_id="root_call",
            part_type="agent_text",
            seq=3,
            content="Here is the summary.",
            call_id="root_call",
            root_call_id="root_call",
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()

    event_rows = [m for m in messages if m.get("role") == "event"]
    if child_receipt:
        assert event_rows == []
    else:
        assert len(event_rows) == 1
        assert event_rows[0]["content"] == "Automation started"
        assert event_rows[0]["metadata"] == {
            "ui_hidden": True,
            "trigger_type": "automation_run",
            "trigger_link": {"url": "https://example.com/source", "label": "Open source"},
        }
    assistant = next(message for message in messages if message.get("role") == "assistant")
    assert "request_user_part_id" not in assistant
    assert assistant["metadata"]["trigger_seed_part_id"] == "msg_bg_sub_agent_sub_call_1"
