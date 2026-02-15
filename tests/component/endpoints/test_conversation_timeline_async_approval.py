import types

import pytest

from app.endpoints.conversations import _build_timeline_from_parts
from framework.database.base import ConversationPartData
from framework.utils.datetime_utils import utc_now_naive


def _part(part_type: str, seq: int, **kwargs) -> ConversationPartData:
    return ConversationPartData(
        part_id=f"p_{seq}",
        conversation_id="conv_test",
        part_type=part_type,
        seq=seq,
        content=kwargs.pop("content", None),
        started_at=kwargs.pop("started_at", utc_now_naive()),
        **kwargs,
    )


def _metric(call_id: str):
    return types.SimpleNamespace(
        metric_id="m1",
        call_id=call_id,
        conversation_id="conv_test",
        total_cost=0.1,
        duration_ms=1200,
        timestamp=utc_now_naive(),
        custom_metrics={
            "primary_model": "openai/gpt-5.2",
            "primary_total_tokens": 123,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.7,
        },
    )


@pytest.mark.core
def test_timeline_projects_async_tool_approval_event():
    parts = [
        _part("user", 0, content="Send this email"),
        _part("agent", 1, content="Starting background send.", call_id="a1"),
        _part(
            "tool",
            2,
            call_id="t1",
            parent_call_id="a1",
            root_call_id="a1",
            tool_name="sendEmail",
            status="running",
            input_data={"to": "x@example.com", "blocking": False},
        ),
        _part(
            "agent",
            3,
            content="",
            call_id="t1",
            parent_call_id="t1",
            root_call_id="a1",
            extra_metadata={
                "approval_event_type": "approval_required",
                "approval_payload": {
                    "id": "appr_1",
                    "tool_name": "sendEmail",
                    "arguments": {"to": "x@example.com"},
                },
                "background": True,
            },
        ),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a1")], attachments=None)
    assistant_messages = [m for m in messages if m.get("role") == "assistant"]
    assert assistant_messages, "Expected assistant message in timeline output"
    events = assistant_messages[0].get("unifiedEvents") or []
    approval_events = [e for e in events if e.get("type") == "approval_required"]
    assert approval_events, "Expected approval_required event from persisted background approval state"
    start_events = [e for e in events if e.get("type") == "start" and e.get("call_id") == "t1"]
    assert start_events, "Expected tool start event"
    assert start_events[0].get("metadata", {}).get("non_blocking") is True

