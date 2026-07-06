"""Tests for per-user-message datetime context across LLM history.

Prior user turns are wrapped at history-rebuild time with compact
``<sent_at/>`` anchors derived from ``conversation_parts.started_at``. The
active-turn injector renders the live user turn with that same compact anchor
and carries request-scoped datetime/current context in a trailing temporary suffix.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from framework.agents._prompt_mixin import PromptMixin
from framework.agents.history_rebuilder import _wrap_with_datetime_reminder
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


def test_format_datetime_block_invalid_tz_falls_back_to_utc_only():
    moment = datetime(2026, 4, 20, 14, 30, 0, tzinfo=timezone.utc)
    block = format_datetime_block(moment, user_tz="Not/A/Zone")
    assert "utc_iso:" in block
    assert "user_timezone" not in block


# ---------------------------------------------------------------------------
# _wrap_with_datetime_reminder — history rebuilder helper
# ---------------------------------------------------------------------------


def test_wrap_prepends_reminder_to_string_content():
    started = datetime(2026, 4, 20, 14, 30, 0)
    wrapped = _wrap_with_datetime_reminder("Check my calendar", started)
    assert wrapped.startswith("<system_context>")
    assert '<sent_at utc="2026-04-20T14:30:00+00:00"/>' in wrapped
    assert " local=" not in wrapped
    # Original content preserved after the reminder
    assert wrapped.endswith("Check my calendar")


def test_wrap_uses_timezone_independent_utc_anchor():
    started = datetime(2026, 4, 20, 14, 30, 0)
    wrapped = _wrap_with_datetime_reminder("ping", started)
    assert '<sent_at utc="2026-04-20T14:30:00+00:00"/>' in wrapped
    assert " local=" not in wrapped


def test_wrap_returns_content_unchanged_when_started_at_missing():
    assert _wrap_with_datetime_reminder("hi", None) == "hi"
    assert _wrap_with_datetime_reminder("hi", "not-a-datetime") == "hi"


def test_wrap_handles_empty_string():
    started = datetime(2026, 4, 20, 14, 30, 0)
    wrapped = _wrap_with_datetime_reminder("", started)
    assert wrapped.startswith("<system_context>")
    assert wrapped.endswith("</system_context>")


def test_wrap_handles_multipart_vision_content():
    started = datetime(2026, 4, 20, 14, 30, 0)
    content = [
        {"type": "text", "text": "describe this image"},
        {"type": "image_url", "image_url": {"url": "data:..."}},
    ]
    wrapped = _wrap_with_datetime_reminder(content, started)
    assert isinstance(wrapped, list)
    assert len(wrapped) == 3
    assert wrapped[0]["type"] == "text"
    assert "<sent_at " in wrapped[0]["text"]
    # Original parts preserved in order.
    assert wrapped[1] == content[0]
    assert wrapped[2] == content[1]


# ---------------------------------------------------------------------------
# Double-wrap guard in _inject_runtime_context_into_messages
# ---------------------------------------------------------------------------


class _MixinHost(PromptMixin):
    """Minimal stub surfacing PromptMixin methods without pulling in Agent."""

    def __init__(self):
        self._include_datetime: bool | None = None


def test_rebuilder_datetime_prefix_present_detects_string_form():
    host = _MixinHost()
    assert (
        host._rebuilder_datetime_prefix_present("<system_context>\n<datetime>\n</datetime>\n</system_context>\nhi")
        is True
    )
    assert host._rebuilder_datetime_prefix_present("no reminders here") is False
    assert host._rebuilder_datetime_prefix_present("") is False
    assert host._rebuilder_datetime_prefix_present(None) is False


def test_rebuilder_datetime_prefix_present_detects_multipart_form():
    host = _MixinHost()
    content = [
        {"type": "text", "text": "<system_context>\n<datetime>\n</datetime>\n</system_context>\n\nask"},
        {"type": "image_url", "image_url": {"url": "..."}},
    ]
    assert host._rebuilder_datetime_prefix_present(content) is True

    content_clean = [{"type": "text", "text": "just text"}]
    assert host._rebuilder_datetime_prefix_present(content_clean) is False


def test_rebuilder_datetime_prefix_present_ignores_bare_tag_in_user_content():
    """A user message that happens to contain a bare <datetime> tag (pasted
    XML, a debug snippet) must NOT trick the guard into skipping the
    active-turn reminder. The guard matches only the rebuilder's anchored
    wrap."""
    host = _MixinHost()
    assert host._rebuilder_datetime_prefix_present("here is a <datetime> tag I pasted") is False
    multipart = [{"type": "text", "text": "pasted <datetime> from docs"}]
    assert host._rebuilder_datetime_prefix_present(multipart) is False


def test_rebuilder_datetime_prefix_present_rejects_non_content_objects():
    host = _MixinHost()
    wrapped = "<system_context>\n<datetime>\n</datetime>\n</system_context>\nhi"

    assert host._rebuilder_datetime_prefix_present(wrapped) is True
    assert host._rebuilder_datetime_prefix_present("pasted <datetime> from docs") is False
    assert host._rebuilder_datetime_prefix_present([{"type": "text", "text": wrapped}]) is True
    assert host._rebuilder_datetime_prefix_present({"text": wrapped}) is False


def test_inject_skips_datetime_when_latest_user_already_has_one():
    host = _MixinHost()
    pre_wrapped = "<system_context>\n<datetime>\n</datetime>\n</system_context>\n\nFollow up?"
    messages = [
        {"role": "system", "content": "stable prefix"},
        {"role": "user", "content": "initial question"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": pre_wrapped},
    ]
    result = host._inject_runtime_context_into_messages(
        messages=messages,
        request_context=RuntimeContext(user_timezone="America/New_York", include_datetime=True),
    )
    # The rebuilder's datetime is still there.
    assert "<datetime>" in result[-1]["content"]
    # But no SECOND <datetime> was appended (count stays at 1).
    assert result[-1]["content"].count("<datetime>") == 1


def test_inject_still_adds_page_when_latest_has_datetime_already():
    """Datetime is skipped; page reminder (different slot) still applies."""
    host = _MixinHost()
    pre_wrapped = "<system_context>\n<datetime>\n</datetime>\n</system_context>\n\nFollow up?"
    messages = [
        {"role": "system", "content": "stable prefix"},
        {"role": "user", "content": pre_wrapped},
    ]
    result = host._inject_runtime_context_into_messages(
        messages=messages,
        request_context=RuntimeContext(
            include_datetime=True,
            runtime_prompt_blocks={"page": "<page_context>home</page_context>"},
        ),
    )
    # Datetime still exactly once (from the rebuilder)
    assert len(result) == 2
    assert result[1]["content"].count("<datetime>") == 1
    # Page reminder was appended to the active user turn.
    assert "<page_context>home</page_context>" in result[1]["content"]


def test_inject_adds_datetime_when_latest_has_none():
    host = _MixinHost()
    messages = [
        {"role": "system", "content": "stable prefix"},
        {"role": "user", "content": "raw question, no prewrap"},
    ]
    result = host._inject_runtime_context_into_messages(
        messages=messages,
        request_context=RuntimeContext(include_datetime=True),
    )
    assert result[-1]["content"].count("<datetime>") == 1


def test_inject_adds_full_datetime_when_latest_has_compact_sent_at_anchor():
    host = _MixinHost()
    compact_anchor = _wrap_with_datetime_reminder("raw question", datetime(2026, 4, 20, 14, 30, 0))
    messages = [
        {"role": "system", "content": "stable prefix"},
        {"role": "user", "content": compact_anchor},
    ]
    result = host._inject_runtime_context_into_messages(
        messages=messages,
        request_context=RuntimeContext(user_timezone="America/New_York", include_datetime=True),
    )
    assert "<sent_at " in result[1]["content"]
    assert result[-1]["content"].count("<datetime>") == 1
    assert "user_timezone: America/New_York" in result[-1]["content"]


# ---------------------------------------------------------------------------
# History rebuilder integration — wrap applied to user parts
# ---------------------------------------------------------------------------


def _make_rebuilder_instance(parts):
    """Import here to avoid triggering DB imports at module load."""
    from framework.agents.history_rebuilder import _HistoryRebuilder

    return _HistoryRebuilder(conversation_id="conv_test", parent_call_id=None, all_parts=parts)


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


def test_rebuilder_falls_through_when_started_at_missing():
    part = SimpleNamespace(
        part_id="p1",
        part_type="user",
        seq=0,
        content="anchor",
        enrichment_data=None,
        started_at=None,
        parent_call_id=None,
    )
    rb = _make_rebuilder_instance([part])
    rb._append_user_message(part)
    (msg,) = rb._history
    # No reminder wrap, raw content preserved.
    assert msg["content"] == "anchor"


def test_live_turn_prefix_matches_rebuilt_replay_through_tool_result():
    """Turn N live rendering must match turn N+1 replay through the last tool result.

    Volatile active-turn context is still present for the live request, but only
    as a trailing temporary suffix after the stable history prefix. Session
    context such as user memory is built into the stable system prefix outside
    this active-turn injector.
    """
    host = _MixinHost()
    started_at = datetime(2026, 4, 20, 14, 30, 0)
    replay_safe_content = "look this up\n\n<system_context>\n<page_context>Pipeline</page_context>\n</system_context>"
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
                    "id": "tool_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": json.dumps({"query": "x"})},
                }
            ],
        },
        {
            "role": MessageRole.TOOL,
            "tool_call_id": "tool_1",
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
            id="u1",
            conversation_id="conv-1",
            part_type="user",
            seq=1,
            content="look this up",
            enrichment_data={TURN_INPUT_ENRICHMENT_KEY: build_turn_input_artifact(replay_safe_content)},
            started_at=started_at,
        ),
        ConversationPartData(
            id="tr1",
            conversation_id="conv-1",
            part_type="tool_request",
            seq=2,
            call_id="tool_1",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="lookup",
            input_data={"query": "x"},
            status="running",
        ),
        ConversationPartData(
            id="tr1__response",
            conversation_id="conv-1",
            part_type="tool_response",
            seq=3,
            call_id="tool_1",
            parent_call_id="root_1",
            root_call_id="root_1",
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
    assert live_rendered[-1]["role"] == MessageRole.SYSTEM
    assert "<datetime>" in live_rendered[-1]["content"]
    assert "<user_memory>" not in live_rendered[-1]["content"]
    assert "<user_memory>" not in replayed[0]["content"]
