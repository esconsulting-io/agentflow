from datetime import datetime, timezone
import os
import sys
import time
import types

import pytest

# Optional dependency used by artifact parsing; not needed for timeline unit tests.
sys.modules.setdefault("xmltodict", types.SimpleNamespace())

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
                "interaction_event_type": "approval_required",
                "interaction_payload": {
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


@pytest.mark.core
def test_timeline_keeps_cancelled_root_assistant_turn_without_content():
    parts = [
        _part("user", 0, content="Do the thing"),
        _part("agent", 1, content="", call_id="a_cancel", status="cancelled"),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_cancel")], attachments=None)
    assistant_messages = [m for m in messages if m.get("role") == "assistant"]
    assert len(assistant_messages) == 1

    events = assistant_messages[0].get("unifiedEvents") or []
    root_end_events = [
        e
        for e in events
        if e.get("type") == "end" and not e.get("parent_call_id") and e.get("call_id") == "a_cancel"
    ]
    assert len(root_end_events) == 1
    end_event = root_end_events[0]
    assert end_event.get("metadata", {}).get("display_name") == "Cancelled"
    assert end_event.get("metadata", {}).get("execution_status") == "cancelled"
    assert end_event.get("content", {}).get("cancelled") is True


@pytest.mark.core
def test_timeline_projects_ui_hidden_user_part_as_event():
    parts = [
        _part(
            "user",
            0,
            content="synthetic follow-up prompt",
            extra_metadata={
                "ui_hidden": True,
                "trigger_type": "scheduled_sleep",
                "trigger_display": "Scheduled wake-up after 5 minutes",
            },
        ),
        _part("agent", 1, content="Waking up now.", call_id="a_event"),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_event")], attachments=None)
    assert len(messages) == 2

    event_message = messages[0]
    assert event_message.get("type") == "event"
    assert event_message.get("role") == "event"
    assert event_message.get("content") == "Scheduled wake-up after 5 minutes"
    assert event_message.get("metadata", {}).get("trigger_type") == "scheduled_sleep"

    assistant_message = messages[1]
    assert assistant_message.get("type") == "message"
    assert assistant_message.get("role") == "assistant"


@pytest.mark.core
def test_timeline_treats_naive_datetimes_as_utc():
    original_tz = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "America/New_York"
        if hasattr(time, "tzset"):
            time.tzset()

        naive_utc_timestamp = datetime(2026, 2, 26, 1, 48, 51, 603264)
        expected_ms = int(
            naive_utc_timestamp.replace(tzinfo=timezone.utc).timestamp() * 1000
        )
        parts = [
            _part(
                "user",
                0,
                content="hello",
                started_at=naive_utc_timestamp,
            ),
        ]

        messages = _build_timeline_from_parts(parts=parts, metrics=[], attachments=None)
        assert messages[0]["timestamp"] == expected_ms
    finally:
        if original_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original_tz
        if hasattr(time, "tzset"):
            time.tzset()

