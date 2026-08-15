"""Tests for per-user-message datetime context across LLM history.

Prior user turns are wrapped at history-rebuild time with compact
``<sent_at/>`` anchors derived from ``conversation_parts.started_at``. The
active-turn injector renders the live user turn with that same compact anchor
and carries request-scoped datetime/current context in a trailing temporary
system message.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from framework.agents._prompt_mixin import PromptMixin
from framework.agents.message_seq import SEQ_KEY
from framework.database.base import ConversationPartData
from framework.execution.runtime_context import RuntimeContext
from framework.models.enums import USER_TURN_STARTED_AT_KEY, MessageRole
from framework.prompts.context_aggregation import TURN_INPUT_ENRICHMENT_KEY, build_turn_input_artifact
from framework.utils.datetime_utils import format_datetime_block

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# format_datetime_block — pure helper
# ---------------------------------------------------------------------------


def test_format_datetime_block_utc_only_when_no_tz():
    moment = datetime(2026, 4, 20, 14, 30, 0, tzinfo=timezone.utc)
    block = format_datetime_block(moment)
    assert "<datetime>" in block
    assert "utc_iso: 2026-04-20T14:30:00+00:00" in block
    assert "utc_date: 2026-04-20" in block
    assert "utc_day_of_week: Monday" in block
    # No user-tz block when no tz passed
    assert "user_timezone" not in block


def test_format_datetime_block_adds_user_local_when_tz_given():
    moment = datetime(2026, 4, 20, 14, 30, 0, tzinfo=timezone.utc)
    block = format_datetime_block(moment, user_tz="America/New_York")
    assert "utc_iso: 2026-04-20T14:30:00+00:00" in block
    assert "user_timezone: America/New_York" in block
    assert "user_iso: 2026-04-20T10:30:00-04:00" in block
    assert "user_day_of_week: Monday" in block


def test_format_datetime_block_treats_naive_as_utc():
    """``conversation_parts.started_at`` is naive UTC per
    ``utc_now_naive``. The helper must not treat it as local time.
    """
    naive = datetime(2026, 4, 20, 14, 30, 0)
    aware = datetime(2026, 4, 20, 14, 30, 0, tzinfo=timezone.utc)
    assert format_datetime_block(naive) == format_datetime_block(aware)


class _MixinHost(PromptMixin):
    """Minimal stub surfacing PromptMixin methods without pulling in Agent."""

    def __init__(self):
        self._include_datetime: bool | None = None


# ---------------------------------------------------------------------------
# History rebuilder integration — wrap applied to user parts
# ---------------------------------------------------------------------------


def _make_rebuilder_instance(parts):
    """Import here to avoid triggering DB imports at module load."""
    from framework.agents.history_rebuilder import _HistoryRebuilder

    return _HistoryRebuilder(conversation_id=str(uuid4()), parent_call_id=None, all_parts=parts)


def test_rebuilder_keeps_historical_sent_at_timezone_independent():
    from framework.agents.history_rebuilder import _HistoryRebuilder

    part = SimpleNamespace(
        part_id="p1",
        part_type="user",
        seq=0,
        content="hello",
        enrichment_data=None,
        started_at=datetime(2026, 4, 20, 14, 30, 0),
        parent_call_id=None,
    )
    rb = _HistoryRebuilder(
        conversation_id="conv",
        parent_call_id=None,
        all_parts=[part],
        user_timezone="America/New_York",
    )
    rb._append_user_message(part)
    (msg,) = rb._history
    assert "<sent_at " in msg["content"]
    assert "America/New_York" not in msg["content"]


def test_rebuilder_wraps_each_user_part_with_its_started_at():
    user_part_a = SimpleNamespace(
        part_id="p1",
        part_type="user",
        seq=0,
        content="first question",
        enrichment_data=None,
        started_at=datetime(2026, 4, 20, 9, 0, 0),
        parent_call_id=None,
    )
    user_part_b = SimpleNamespace(
        part_id="p2",
        part_type="user",
        seq=2,
        content="follow_up",
        enrichment_data=None,
        started_at=datetime(2026, 4, 21, 10, 0, 0),
        parent_call_id=None,
    )
    rb = _make_rebuilder_instance([user_part_a, user_part_b])
    rb._append_user_message(user_part_a)
    rb._append_user_message(user_part_b)

    msg_a, msg_b = rb._history
    assert 'utc="2026-04-20T09:00:00+00:00"' in msg_a["content"]
    assert "first question" in msg_a["content"]
    assert 'utc="2026-04-21T10:00:00+00:00"' in msg_b["content"]
    assert "follow_up" in msg_b["content"]


def test_rebuilder_preserves_multipart_vision_content_with_sent_at_anchor():
    content = [
        {"type": "text", "text": "describe this image"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
    ]
    part = SimpleNamespace(
        part_id=str(uuid4()),
        part_type="user",
        seq=0,
        content=content,
        enrichment_data=None,
        started_at=datetime(2026, 4, 20, 14, 30, 0),
        parent_call_id=None,
    )
    rebuilder = _make_rebuilder_instance([part])
    rebuilder._append_user_message(part)

    (message,) = rebuilder._history
    assert message["content"][0] == {
        "type": "text",
        "text": '<turn_context>\n<sent_at utc="2026-04-20T14:30:00+00:00"/>\n</turn_context>',
    }
    assert message["content"][1:] == content


def test_live_turn_prefix_matches_rebuilt_replay_through_tool_result():
    """Turn N live rendering must match turn N+1 replay through the last tool result.

    Volatile active-turn context is still present for the live request, but only
    after the conversation history, while remaining request-scoped. Session
    context such as user memory is built into the stable system prefix outside
    this active-turn injector.
    """
    host = _MixinHost()
    started_at = datetime(2026, 4, 20, 14, 30, 0)
    replay_safe_content = "look this up\n\n<turn_context>\n<page_context>Pipeline</page_context>\n</turn_context>"
    tool_call_id = str(uuid4())
    root_call_id = str(uuid4())
    conversation_id = str(uuid4())
    live_messages = [
        {"role": "system", "content": "stable system prefix"},
        {
            "role": MessageRole.USER,
            "content": "look this up",
            USER_TURN_STARTED_AT_KEY: started_at,
        },
        {
            "role": MessageRole.ASSISTANT,
            "content": "",
            "tool_calls": [
                {
                    "id": tool_call_id,
                    "type": "function",
                    "function": {"name": "lookup", "arguments": json.dumps({"query": "x"})},
                }
            ],
        },
        {
            "role": MessageRole.TOOL,
            "tool_call_id": tool_call_id,
            "name": "lookup",
            "content": json.dumps({"answer": "ok"}),
        },
    ]
    request_context = RuntimeContext(
        include_datetime=True,
        runtime_prompt_blocks={
            "page": "<page_context>Pipeline</page_context>",
            "user_memory": "<user_memory>\n- prefers terse answers\n</user_memory>",
        },
    )

    live_rendered = host._inject_runtime_context_into_messages(
        messages=live_messages,
        request_context=request_context,
    )

    parts = [
        ConversationPartData(
            id=str(uuid4()),
            conversation_id=conversation_id,
            part_type="user",
            seq=1,
            content="look this up",
            enrichment_data={TURN_INPUT_ENRICHMENT_KEY: build_turn_input_artifact(replay_safe_content)},
            started_at=started_at,
        ),
        ConversationPartData(
            id=str(uuid4()),
            conversation_id=conversation_id,
            part_type="tool_request",
            seq=2,
            call_id=tool_call_id,
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="lookup",
            input_data={"query": "x"},
            status="running",
        ),
        ConversationPartData(
            id=str(uuid4()),
            conversation_id=conversation_id,
            part_type="tool_response",
            seq=3,
            call_id=tool_call_id,
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="lookup",
            output_data={"answer": "ok"},
            status="completed",
        ),
    ]
    replayed = _make_rebuilder_instance(parts).run()

    stable_message_keys_to_strip = {USER_TURN_STARTED_AT_KEY, SEQ_KEY}
    live_stable_prefix = [
        {key: value for key, value in message.items() if key != USER_TURN_STARTED_AT_KEY}
        for message in live_rendered[1:4]
    ]
    replayed_stable_prefix = [
        {key: value for key, value in message.items() if key not in stable_message_keys_to_strip}
        for message in replayed
    ]
    assert live_stable_prefix == replayed_stable_prefix
    assert live_rendered[4]["role"] == MessageRole.SYSTEM
    assert "<request_context>" in live_rendered[4]["content"]
    assert "<datetime>" in live_rendered[4]["content"]
    assert "<user_memory>" not in live_rendered[4]["content"]
    assert "<user_memory>" not in replayed[0]["content"]
