"""Tests for ``build_sub_agent_scoped_history``.

The rebuild produces proper LLM chat-history shape from persisted
conversation_parts: each iteration's ``agent_text`` becomes one assistant
message with its tool_calls attached; ``tool_request``/``tool_response``
rows become ``tool`` messages keyed by ``tool_call_id``; the final
iteration's assistant message has no tool_calls.
"""

from datetime import datetime, timezone
import json

import pytest

from framework.agents.history_rebuilder import (
    build_sub_agent_scoped_history,
    build_sub_agent_scoped_history_with_seq_map,
)
from framework.database.base import ConversationPartData

pytestmark = pytest.mark.unit


CONV = "conv_rebuild"
SUB_CALL_ID = "subagent_call_42"
ROOT_CALL_ID = "main_call"


def _user_part(seq: int, content: str) -> ConversationPartData:
    return ConversationPartData(
        id=f"user_{seq}",
        conversation_id=CONV,
        part_type="user",
        seq=seq,
        content=content,
        parent_call_id=SUB_CALL_ID,
        root_call_id=ROOT_CALL_ID,
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def _agent_text_part(
    seq: int,
    content: str,
    *,
    final: bool = False,
    thinking_blocks: list[dict] | None = None,
) -> ConversationPartData:
    extra: dict = {}
    if final or thinking_blocks:
        if final:
            extra["final_response"] = True
        if thinking_blocks:
            extra["thinking_blocks"] = thinking_blocks
    return ConversationPartData(
        id=f"agent_text_{seq}",
        conversation_id=CONV,
        part_type="agent_text",
        seq=seq,
        content=content,
        call_id=SUB_CALL_ID,
        parent_call_id=SUB_CALL_ID,
        root_call_id=ROOT_CALL_ID,
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
        extra_metadata=extra,
    )


def _agent_reasoning_part(seq: int, content: str) -> ConversationPartData:
    return ConversationPartData(
        id=f"agent_reasoning_{seq}",
        conversation_id=CONV,
        part_type="agent_reasoning",
        seq=seq,
        content=content,
        call_id=SUB_CALL_ID,
        parent_call_id=SUB_CALL_ID,
        root_call_id=ROOT_CALL_ID,
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def _tool_request_part(
    seq: int,
    *,
    call_id: str,
    tool_name: str,
    args: dict,
    extra_metadata: dict | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=call_id,
        conversation_id=CONV,
        part_type="tool_request",
        seq=seq,
        call_id=call_id,
        parent_call_id=SUB_CALL_ID,
        root_call_id=ROOT_CALL_ID,
        tool_name=tool_name,
        input_data=args,
        status="completed",
        extra_metadata=extra_metadata or {},
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def _tool_response_part(
    seq: int,
    *,
    call_id: str,
    tool_name: str,
    output: dict,
) -> ConversationPartData:
    return ConversationPartData(
        id=f"resp_{call_id}",
        conversation_id=CONV,
        part_type="tool_response",
        seq=seq,
        call_id=call_id,
        parent_call_id=SUB_CALL_ID,
        root_call_id=ROOT_CALL_ID,
        tool_name=tool_name,
        output_data=output,
        status="completed",
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def test_rebuild_empty_parts_returns_empty_history():
    assert build_sub_agent_scoped_history([]) == []
    assert build_sub_agent_scoped_history(None) == []


def test_rebuild_single_iteration_no_tools_produces_user_assistant_pair():
    """Simple single-turn sub-agent invocation with a final answer."""
    parts = [
        _user_part(1, "what's the answer?"),
        _agent_text_part(2, "42", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)
    assert history == [
        {"role": "user", "content": "what's the answer?"},
        {"role": "assistant", "content": "42"},
    ]


def test_rebuild_iteration_with_tool_call_includes_tool_call_and_result():
    """Iteration with one tool call → assistant_with_tool_calls + tool_message + final assistant."""
    parts = [
        _user_part(1, "search for X"),
        _agent_text_part(2, "Searching..."),
        _tool_request_part(3, call_id="tc_1", tool_name="search", args={"query": "X"}),
        _tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": ["a", "b"]}),
        _agent_text_part(5, "Found 2 results.", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)

    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]

    user_msg = history[0]
    assert user_msg["content"] == "search for X"

    iter1 = history[1]
    assert iter1["content"] == "Searching..."
    assert "tool_calls" in iter1
    assert len(iter1["tool_calls"]) == 1
    assert iter1["tool_calls"][0]["id"] == "tc_1"
    assert iter1["tool_calls"][0]["function"]["name"] == "search"
    args = json.loads(iter1["tool_calls"][0]["function"]["arguments"])
    assert args == {"query": "X"}

    tool_msg = history[2]
    assert tool_msg["tool_call_id"] == "tc_1"
    assert tool_msg["name"] == "search"
    parsed = json.loads(tool_msg["content"])
    assert parsed == {"hits": ["a", "b"]}

    final = history[3]
    assert final["content"] == "Found 2 results."
    assert "tool_calls" not in final


def test_rebuild_with_seq_map_tracks_history_message_source_rows():
    parts = [
        _user_part(1, "search for X"),
        _agent_text_part(2, "Searching..."),
        _tool_request_part(3, call_id="tc_1", tool_name="search", args={"query": "X"}),
        _tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": ["a", "b"]}),
        _agent_text_part(5, "Found 2 results.", final=True),
    ]

    history, seq_map = build_sub_agent_scoped_history_with_seq_map(parts)

    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]
    assert seq_map == [1, 2, 4, 5]


def test_rebuild_multi_iteration_with_multiple_tool_calls_per_iteration():
    """Two iterations, the first with 2 parallel tool calls."""
    parts = [
        _user_part(1, "do A and B"),
        _agent_text_part(2, "Working on it"),
        _tool_request_part(3, call_id="tc_a", tool_name="do_a", args={}),
        _tool_request_part(4, call_id="tc_b", tool_name="do_b", args={}),
        _tool_response_part(5, call_id="tc_a", tool_name="do_a", output={"ok": "a"}),
        _tool_response_part(6, call_id="tc_b", tool_name="do_b", output={"ok": "b"}),
        _agent_text_part(7, "Done both A and B.", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)

    assert [m["role"] for m in history] == ["user", "assistant", "tool", "tool", "assistant"]

    iter1 = history[1]
    assert len(iter1["tool_calls"]) == 2
    tc_ids = {tc["id"] for tc in iter1["tool_calls"]}
    assert tc_ids == {"tc_a", "tc_b"}

    tool_msgs = [history[2], history[3]]
    tool_ids = {m["tool_call_id"] for m in tool_msgs}
    assert tool_ids == {"tc_a", "tc_b"}


def test_rebuild_reasoning_attaches_to_assistant_message():
    """``agent_reasoning`` rows become ``reasoning_content`` on the assistant message."""
    parts = [
        _user_part(1, "think hard about it"),
        _agent_reasoning_part(2, "Pondering options..."),
        _agent_text_part(3, "After reflection: 42.", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)

    assert [m["role"] for m in history] == ["user", "assistant"]
    final = history[1]
    assert final["content"] == "After reflection: 42."
    assert final["reasoning_content"] == "Pondering options..."


def test_rebuild_no_tool_calls_means_no_tool_calls_field_on_final_message():
    """The final iteration's assistant message must not carry an empty tool_calls field."""
    parts = [
        _user_part(1, "ping"),
        _agent_text_part(2, "pong", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)
    final = history[-1]
    assert final["role"] == "assistant"
    assert "tool_calls" not in final


def test_rebuild_does_not_concatenate_consecutive_agent_text_rows():
    """Old behavior merged consecutive agent_text into one assistant; new shape splits them."""
    parts = [
        _user_part(1, "q"),
        _agent_text_part(2, "first iteration text"),
        _agent_text_part(3, "second iteration text", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)

    # New shape: 1 user + 2 assistants (one per iteration).
    assert [m["role"] for m in history] == ["user", "assistant", "assistant"]
    assert history[1]["content"] == "first iteration text"
    assert history[2]["content"] == "second iteration text"
    # NOT the old "first iteration text\n\nsecond iteration text".
    assert "\n\nsecond" not in history[1]["content"]


def test_rebuild_two_invocations_alternates_user_assistant():
    """Two separate sub-agent invocations: user→assistant→user→assistant."""
    parts = [
        _user_part(1, "first question"),
        _agent_text_part(2, "first answer", final=True),
        _user_part(10, "follow-up question"),
        _agent_text_part(11, "follow-up answer", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)
    assert [m["role"] for m in history] == ["user", "assistant", "user", "assistant"]
    assert history[0]["content"] == "first question"
    assert history[1]["content"] == "first answer"
    assert history[2]["content"] == "follow-up question"
    assert history[3]["content"] == "follow-up answer"


def test_rebuild_tool_request_without_matching_response_synthesizes_placeholder():
    """If a tool_response is missing (e.g. orphaned by a crash), the rebuild
    synthesizes a placeholder ``tool`` message so each ``tool_calls`` entry
    on an assistant message is followed by a matching ``tool`` message —
    required by the chat-completion contract."""
    parts = [
        _user_part(1, "do A"),
        _agent_text_part(2, "trying"),
        _tool_request_part(3, call_id="tc_orphan", tool_name="do_a", args={}),
        # No matching tool_response.
        _agent_text_part(4, "gave up", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)
    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]
    iter1 = history[1]
    assert "tool_calls" in iter1
    assert iter1["tool_calls"][0]["id"] == "tc_orphan"
    placeholder = history[2]
    assert placeholder["tool_call_id"] == "tc_orphan"
    assert "interrupted" in placeholder["content"].lower()


def test_rebuild_restores_thinking_blocks_from_extra_metadata():
    """Anthropic-signed thinking blocks persisted on agent_text rows are
    restored on the assistant message so chained Anthropic calls can replay
    them verbatim (required to keep extended thinking enabled across
    re-invocations)."""
    blocks = [
        {"type": "thinking", "thinking": "step 1", "signature": "sig_1"},
        {"type": "thinking", "thinking": "step 2", "signature": "sig_2"},
    ]
    parts = [
        _user_part(1, "explain"),
        _agent_text_part(2, "here is my answer", final=True, thinking_blocks=blocks),
    ]
    history = build_sub_agent_scoped_history(parts)
    assert [m["role"] for m in history] == ["user", "assistant"]
    asst = history[1]
    assert asst.get("thinking_blocks") == blocks


def test_rebuild_assistant_without_thinking_blocks_omits_field():
    """Rows without thinking_blocks must not gain an empty field on the
    rebuilt assistant message."""
    parts = [
        _user_part(1, "ping"),
        _agent_text_part(2, "pong", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)
    asst = history[1]
    assert "thinking_blocks" not in asst


# ---------------------------------------------------------------------------
# OpenAI encrypted reasoning payload round-trip (reasoning_items)
# ---------------------------------------------------------------------------


_REASONING_ITEMS_PAYLOAD = {
    "model": "openai/gpt-5.4",
    "items": [
        {
            "id": "rs_1",
            "encrypted_content": "ENCRYPTED_BLOB",
            "summary": [{"type": "summary_text", "text": "deciding which tool to call"}],
            "next_call_id": "tc_1",
        }
    ],
}


def test_rebuild_restores_reasoning_items_from_tool_request_extra_metadata():
    """The OpenAI encrypted reasoning payload persisted on the iteration's
    first tool_request row re-attaches to the rebuilt assistant tool turn so
    a non-chained Responses request can replay it."""
    parts = [
        _user_part(1, "look this up"),
        _agent_text_part(2, ""),
        _tool_request_part(
            3,
            call_id="tc_1",
            tool_name="search",
            args={"q": "x"},
            extra_metadata={"reasoning_items": _REASONING_ITEMS_PAYLOAD},
        ),
        _tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _agent_text_part(5, "found it", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)
    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]
    tool_turn = history[1]
    assert tool_turn["tool_calls"][0]["id"] == "tc_1"
    assert tool_turn["reasoning_items"] == _REASONING_ITEMS_PAYLOAD
    # The final text turn carries no payload (its reasoning is never replayed).
    assert "reasoning_items" not in history[3]


def test_rebuild_assistant_without_reasoning_items_omits_field():
    parts = [
        _user_part(1, "look this up"),
        _agent_text_part(2, ""),
        _tool_request_part(3, call_id="tc_1", tool_name="search", args={"q": "x"}),
        _tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _agent_text_part(5, "found it", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)
    assert "reasoning_items" not in history[1]


def test_main_rebuilder_restores_reasoning_items_from_tool_request_extra_metadata():
    """Same round-trip through the root-scope ``_HistoryRebuilder``: the
    payload on the turn's first tool_request row lands on the rebuilt
    assistant message ahead of its tool results."""
    from types import SimpleNamespace

    from framework.agents.history_rebuilder import _HistoryRebuilder

    tool_part = SimpleNamespace(
        id="tc_1",
        part_id="tc_1",
        part_type="tool_request",
        seq=3,
        call_id="tc_1",
        parent_call_id=None,
        tool_name="search",
        input_data={"q": "x"},
        output_data={"hits": 1},
        error_info=None,
        status="completed",
        extra_metadata={"reasoning_items": _REASONING_ITEMS_PAYLOAD},
    )
    rb = _HistoryRebuilder(conversation_id="conv_main", parent_call_id=None, all_parts=[])
    rb._append_assistant_tool_turn([tool_part], None, force_empty_content=True)
    assistant_msg = rb._history[0]
    assert assistant_msg["tool_calls"][0]["id"] == "tc_1"
    assert assistant_msg["reasoning_items"] == _REASONING_ITEMS_PAYLOAD
    tool_msg = rb._history[1]
    assert tool_msg["tool_call_id"] == "tc_1"


def test_main_rebuilder_without_reasoning_items_omits_field():
    from types import SimpleNamespace

    from framework.agents.history_rebuilder import _HistoryRebuilder

    tool_part = SimpleNamespace(
        id="tc_1",
        part_id="tc_1",
        part_type="tool_request",
        seq=3,
        call_id="tc_1",
        parent_call_id=None,
        tool_name="search",
        input_data={"q": "x"},
        output_data={"hits": 1},
        error_info=None,
        status="completed",
        extra_metadata={},
    )
    rb = _HistoryRebuilder(conversation_id="conv_main", parent_call_id=None, all_parts=[])
    rb._append_assistant_tool_turn([tool_part], None, force_empty_content=True)
    assert "reasoning_items" not in rb._history[0]


# ---------------------------------------------------------------------------
# Gemini thought-signature round-trip (extra_metadata.thought_signature)
# ---------------------------------------------------------------------------


def test_rebuild_restores_thought_signatures_per_tool_call():
    """Gemini thought signatures persisted per tool_request row re-attach as
    ``provider_specific_fields`` on the rebuilt tool_calls entries, so the
    next Gemini request replays each signature on its functionCall part."""
    parts = [
        _user_part(1, "look this up"),
        _agent_text_part(2, ""),
        _tool_request_part(
            3,
            call_id="tc_1",
            tool_name="search",
            args={"q": "x"},
            extra_metadata={"thought_signature": "sig_1"},
        ),
        _tool_request_part(4, call_id="tc_2", tool_name="fetch", args={"url": "y"}),
        _tool_response_part(5, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _tool_response_part(6, call_id="tc_2", tool_name="fetch", output={"ok": True}),
        _agent_text_part(7, "found it", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)
    tool_calls = history[1]["tool_calls"]
    assert tool_calls[0]["provider_specific_fields"] == {"thought_signature": "sig_1"}
    # The signature-less sibling call stays bare — LiteLLM substitutes
    # Google's documented dummy signature for gemini-3 targets.
    assert "provider_specific_fields" not in tool_calls[1]


def test_main_rebuilder_restores_thought_signatures_per_tool_call():
    from types import SimpleNamespace

    from framework.agents.history_rebuilder import _HistoryRebuilder

    def _part(call_id: str, extra_metadata: dict) -> SimpleNamespace:
        return SimpleNamespace(
            id=call_id,
            part_id=call_id,
            part_type="tool_request",
            seq=3,
            call_id=call_id,
            parent_call_id=None,
            tool_name="search",
            input_data={"q": "x"},
            output_data={"hits": 1},
            error_info=None,
            status="completed",
            extra_metadata=extra_metadata,
        )

    rb = _HistoryRebuilder(conversation_id="conv_main", parent_call_id=None, all_parts=[])
    rb._append_assistant_tool_turn(
        [_part("tc_1", {"thought_signature": "sig_1"}), _part("tc_2", {})],
        None,
        force_empty_content=True,
    )
    tool_calls = rb._history[0]["tool_calls"]
    assert tool_calls[0]["provider_specific_fields"] == {"thought_signature": "sig_1"}
    assert "provider_specific_fields" not in tool_calls[1]
