from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.endpoints.conversations import _build_timeline_from_parts
from framework.database.base import ConversationPartData

pytestmark = [pytest.mark.core]


def _part(
    *,
    part_type: str,
    seq: int,
    part_id: str,
    started_at: datetime,
    content: str | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    tool_name: str | None = None,
    status: str | None = None,
    input_data: dict | None = None,
    output_data: dict | None = None,
    completed_at: datetime | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        part_id=part_id,
        conversation_id="conv_interleave_contract",
        part_type=part_type,
        seq=seq,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        tool_name=tool_name,
        status=status,
        input_data=input_data,
        output_data=output_data,
        started_at=started_at,
        completed_at=completed_at,
    )


def _metric(call_id: str):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return SimpleNamespace(
        metric_id=f"m_{call_id}",
        call_id=call_id,
        conversation_id="conv_interleave_contract",
        total_cost=0.05,
        duration_ms=900,
        timestamp=now,
        custom_metrics={
            "primary_model": "openai/gpt-5.2",
            "primary_total_tokens": 99,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.42,
        },
    )


def test_timeline_rehydrates_interleaved_text_tool_text_order_from_parts():
    base_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    root_call_id = "agent_root_1"

    parts = [
        _part(
            part_type="user",
            seq=0,
            part_id="u1",
            content="open the guide",
            started_at=base_ts,
        ),
        _part(
            part_type="agent",
            seq=10,
            part_id="a1_pre",
            content="I can pull any section you want.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=10),
        ),
        _part(
            part_type="tool_request",
            seq=20,
            part_id="t1",
            call_id="tool_1",
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="search_knowledge_base",
            status="completed",
            input_data={"query": "mariana tek"},
            started_at=base_ts + timedelta(milliseconds=20),
        ),
        _part(
            part_type="tool_response",
            seq=21,
            part_id="t1__response",
            call_id="tool_1",
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="search_knowledge_base",
            status="completed",
            output_data={"result": {"hits": 3}},
            started_at=base_ts + timedelta(milliseconds=21),
            completed_at=base_ts + timedelta(milliseconds=21),
        ),
        _part(
            part_type="agent",
            seq=30,
            part_id="a1_post",
            content="Here is what is in the guide at a high level.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=30),
        ),
    ]

    messages = _build_timeline_from_parts(
        parts=parts,
        metrics=[_metric(root_call_id)],
        attachments=[],
        conversation_metadata={},
    )

    assistant_messages = [m for m in messages if m["role"] == "assistant"]
    assert len(assistant_messages) == 1

    events = assistant_messages[0]["unifiedEvents"]
    assert isinstance(events, list) and events

    pre_delta = next(
        e for e in events
        if e.get("type") == "delta" and e.get("content") == "I can pull any section you want."
    )
    tool_start = next(
        e for e in events
        if e.get("type") == "start" and e.get("call_type") == "tool" and e.get("call_id") == "tool_1"
    )
    tool_end = next(
        e for e in events
        if e.get("type") == "end" and e.get("call_type") == "tool" and e.get("call_id") == "tool_1"
    )
    post_delta = next(
        e for e in events
        if e.get("type") == "delta" and e.get("content") == "Here is what is in the guide at a high level."
    )

    assert pre_delta["seq"] < tool_start["seq"] < tool_end["seq"] < post_delta["seq"]
