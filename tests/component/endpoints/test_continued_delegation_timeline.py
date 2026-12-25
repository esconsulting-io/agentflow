"""A continued child remains one conversation, including while its new reply is running."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentflow_core.app.conversations.timeline_service import TimelineBuilder
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id


@pytest.mark.parametrize("status", ["queued", "running", "completed", "cancelled"])
@pytest.mark.parametrize("parent_has_text", [False, True], ids=["before-parent-text", "with-parent-text"])
def test_continuation_updates_original_card_without_crossing_same_named_siblings(status, parent_has_text):
    conversation = f"conv_{uuid4().hex}"
    first, sibling, revision = (uuid4().hex for _ in range(3))
    now = datetime.now(timezone.utc)
    parts = []

    def part(kind, seq, **kwargs):
        item = ConversationPartData(
            id=uuid4().hex,
            conversation_id=conversation,
            part_type=kind,
            seq=seq,
            started_at=now + timedelta(seconds=seq),
            **kwargs,
        )
        parts.append(item)
        return item

    part("user", 0, content="Write and revise two stanzas.")
    part("agent_text", 1, content="Starting writers.", call_id="root", root_call_id="root")
    for call, seq, text in ((first, 2, "Dark draft."), (sibling, 5, "Hopeful draft.")):
        part(
            "sub_agent_request",
            seq,
            call_id=call,
            parent_call_id="root",
            root_call_id="root",
            tool_name="DefaultSubAgent",
            input_data={"message": text, "blocking": False},
            status="completed",
        )
        part("agent_text", seq + 1, call_id=call, parent_call_id=call, root_call_id="root", content=text)
        part(
            "sub_agent_response",
            seq + 2,
            call_id=call,
            parent_call_id="root",
            root_call_id="root",
            status="completed",
            output_data={"result": text},
            completed_at=now + timedelta(seconds=seq + 2),
        )
    part("user", 8, content="Hidden completion.", extra_metadata={"ui_hidden": True})
    if parent_has_text:
        part("agent_text", 9, content="Sending feedback.", call_id="followup", root_call_id="followup")
    part(
        "sub_agent_request",
        10,
        call_id=revision,
        parent_call_id="followup",
        root_call_id="followup",
        tool_name="DefaultSubAgent",
        input_data={"message": "Dark draft.", "blocking": False},
        status=status,
        extra_metadata={"continued_from_task_id": sub_agent_async_job_id(conversation, first)},
    )
    part(
        "user",
        11,
        parent_call_id=revision,
        root_call_id="followup",
        content="Sharpen the dark stanza.",
        extra_metadata={"message_kind": "parent_agent_message"},
    )
    if status in {"completed", "cancelled"}:
        part(
            "agent_text",
            12,
            call_id=revision,
            parent_call_id=revision,
            root_call_id="followup",
            content="Dark revision.",
        )
        part(
            "sub_agent_response",
            13,
            call_id=revision,
            parent_call_id="followup",
            root_call_id="followup",
            status=status,
            output_data={"result": "Dark revision."},
            completed_at=now + timedelta(seconds=13),
        )
    # A completion receipt can split the parent's active execution across UI messages.
    # Its child execution tree still belongs to that execution exactly once.
    if parent_has_text:
        part("user", 14, content="Another completion.", extra_metadata={"ui_hidden": True, "fully_hidden": True})
        part("agent_text", 15, content="Combined poem.", call_id="followup", root_call_id="followup")
    original_parts = deepcopy(parts)
    metrics = [
        SimpleNamespace(
            call_id=call,
            duration_ms=100,
            custom_metrics={
                "primary_model": "openai/gpt-5.4",
                "primary_total_tokens": 10,
                "primary_context_window_size": 128000,
                "primary_context_usage_percentage": 0.1,
            },
        )
        for call in ("root", "followup")
    ]
    messages = TimelineBuilder(parts, metrics).build()
    events = [event for message in messages for event in message.get("unifiedEvents", [])]
    starts = [event for event in events if event["type"] == "start" and event["call_type"] == "sub_agent"]
    assert [event["call_id"] for event in starts] == [first, sibling]
    assert starts[0]["metadata"]["execution_status"] == status
    assert starts[0]["metadata"]["task_id"] == sub_agent_async_job_id(conversation, revision)
    assert starts[0]["content"]["input"]["message"] == "Dark draft."
    transcript = [event for event in events if event["call_id"] == first and event["type"] in {"delta", "message"}]
    assert [event["content"] for event in transcript] == ["Dark draft.", "Sharpen the dark stanza."] + (
        ["Dark revision."] if status in {"completed", "cancelled"} else []
    )
    assert all(event["parent_call_id"] == "root" for event in transcript)
    assert [event["content"] for event in events if event["call_id"] == sibling and event["type"] == "delta"] == [
        "Hopeful draft."
    ]
    assert parts == original_parts
    if not parent_has_text:
        assert not any(event["call_id"] == "followup" and event["type"] == "end" for event in events)
