"""Tests for ``build_sub_agent_scoped_history``.

The rebuild produces proper LLM chat-history shape from persisted
conversation_parts: each iteration's ``agent_text`` becomes one assistant
message with its tool_calls attached; ``tool_request``/``tool_response``
rows become ``tool`` messages keyed by ``tool_call_id``; the final
iteration's assistant message has no tool_calls.
"""

from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from agentflow_core.agents.hydration_retention import stale_tool_results
from agentflow_core.context.system_context import system_event_block
from agentflow_core.conversations.history_rebuilder import (
    REASONING_PROVENANCE_KEY,
    build_sub_agent_scoped_history,
)
from agentflow_core.database.base import ConversationPartData
from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY
from agentflow_core.model_requests.message_seq import SEQ_KEY, message_seq, strip_seq_keys
from agentflow_core.models.system_events import SystemEventKind, build_system_event
from agentflow_core.tools.registry import tool_registry

CONV = "conv_rebuild"
SUB_CALL_ID = "subagent_call_42"
ROOT_CALL_ID = "main_call"


def _delegated_user_text(message: dict) -> str:
    """Assert the delegated user turn carries its anchor; return the text after it.

    ``build_sub_agent_scoped_history`` stamps user parts through the same shared
    helper as the root rebuilder, so a delegated turn is never raw content.
    """
    anchor, separator, body = str(message["content"]).partition("\n\n")
    assert anchor.startswith('<turn_context>\n<sent_at utc="')
    assert separator == "\n\n"
    return body


def _user_part(seq: int, content: str, *, started_at: datetime | None = None) -> ConversationPartData:
    return ConversationPartData(
        id=f"user_{seq}",
        conversation_id=CONV,
        part_type="user",
        seq=seq,
        content=content,
        parent_call_id=SUB_CALL_ID,
        root_call_id=ROOT_CALL_ID,
        started_at=started_at or datetime.now(timezone.utc).replace(tzinfo=None),
    )


def _system_event_part(seq: int, content: str, *, show_in_timeline: bool = True) -> ConversationPartData:
    return ConversationPartData(
        id=f"system_event_{seq}",
        conversation_id=CONV,
        part_type="system_event",
        seq=seq,
        content=content,
        parent_call_id=SUB_CALL_ID,
        root_call_id=ROOT_CALL_ID,
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
        extra_metadata={"show_in_timeline": show_in_timeline},
    )


_PROVENANCE = {"model": "anthropic/claude-sonnet-4-6", "account": "scope-1", "tools_digest": "digest-1"}


def _artifact(*, provenance: dict | None = None, **payload) -> dict:
    """The ``extra_metadata`` a reasoning-artifact anchor row carries."""
    return {
        "reasoning_artifact": {
            "provenance": provenance or _PROVENANCE,
            **{key: value for key, value in payload.items() if value},
        }
    }


def _agent_text_part(
    seq: int,
    content: str,
    *,
    final: bool = False,
    thinking_blocks: list[dict] | None = None,
    reasoning_provenance: dict | None = None,
    reasoning_items: dict | None = None,
) -> ConversationPartData:
    extra: dict = {}
    if final:
        extra["final_response"] = True
    if thinking_blocks or reasoning_items:
        extra.update(
            _artifact(provenance=reasoning_provenance, thinking_blocks=thinking_blocks, reasoning_items=reasoning_items)
        )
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
    status: str = "completed",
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
        status=status,
        extra_metadata=extra_metadata or {},
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def _tool_response_part(
    seq: int,
    *,
    call_id: str,
    tool_name: str,
    output: dict,
    extra_metadata: dict | None = None,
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
        extra_metadata=extra_metadata or {},
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def test_rebuild_empty_parts_returns_empty_history():
    assert build_sub_agent_scoped_history([]) == []
    assert build_sub_agent_scoped_history(None) == []


def test_native_review_boundary_accepts_the_exact_injected_correction():
    correction = _user_part(1, "Add the missing comparison.").model_copy(
        update={"extra_metadata": {"injected": True, "message_kind": "parent_agent_message"}}
    )
    answer = _agent_text_part(2, "Revised proposal", final=True)

    history = build_sub_agent_scoped_history([correction, answer], turn_boundary_part_ids=frozenset({correction.id}))

    assert [message["role"] for message in history] == ["user", "assistant"]
    assert _delegated_user_text(history[0]) == correction.content
    assert history[1]["content"] == answer.content


def test_rebuild_single_iteration_no_tools_produces_user_assistant_pair():
    """Simple single-turn sub-agent invocation with a final answer."""
    parts = [
        _user_part(1, "what's the answer?"),
        _agent_text_part(2, "42", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)
    assert _delegated_user_text(history[0]) == "what's the answer?"
    assert strip_seq_keys(history)[1] == {"role": "assistant", "content": "42"}
    # Each message still carries its source-row seq under ``_seq``.
    assert [message_seq(m) for m in history] == [1, 2]


def test_rebuild_iteration_with_tool_call_includes_tool_call_and_result():
    """Iteration with one tool call → assistant_with_tool_calls + tool_message + final assistant."""
    parts = [
        _user_part(1, "search for X"),
        _agent_text_part(2, "Searching..."),
        _tool_request_part(3, call_id="tc_1", tool_name="search", args={"query": "会议👍"}),
        _tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": ["a", "b"]}),
        _agent_text_part(5, "Found 2 results.", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)

    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]

    assert _delegated_user_text(history[0]) == "search for X"

    iter1 = history[1]
    assert iter1["content"] == "Searching..."
    assert "tool_calls" in iter1
    assert len(iter1["tool_calls"]) == 1
    assert iter1["tool_calls"][0]["id"] == "tc_1"
    assert iter1["tool_calls"][0]["function"]["name"] == "search"
    arguments = iter1["tool_calls"][0]["function"]["arguments"]
    assert "\\u" not in arguments
    args = json.loads(arguments)
    assert args == {"query": "会议👍"}

    tool_msg = history[2]
    assert tool_msg["tool_call_id"] == "tc_1"
    assert tool_msg["name"] == "search"
    parsed = json.loads(tool_msg["content"])
    assert parsed == {"hits": ["a", "b"]}

    final = history[3]
    assert final["content"] == "Found 2 results."
    assert "tool_calls" not in final


def test_rebuild_stamps_source_row_seq_on_messages():
    parts = [
        _user_part(1, "search for X"),
        _agent_text_part(2, "Searching..."),
        _tool_request_part(3, call_id="tc_1", tool_name="search", args={"query": "X"}),
        _tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": ["a", "b"]}),
        _agent_text_part(5, "Found 2 results.", final=True),
    ]

    history = build_sub_agent_scoped_history(parts)

    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]
    assert [message_seq(m) for m in history] == [1, 2, 4, 5]
    # ``_seq`` is the only reserved bookkeeping key on the message dicts.
    assert all(SEQ_KEY in m for m in history)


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
    assert _delegated_user_text(history[0]) == "first question"
    assert history[1]["content"] == "first answer"
    assert _delegated_user_text(history[2]) == "follow-up question"
    assert history[3]["content"] == "follow-up answer"


def test_rebuild_tool_request_without_matching_response_synthesizes_placeholder():
    """If a tool_response is missing (e.g. orphaned by a crash), the rebuild
    synthesizes a placeholder ``tool`` message so each ``tool_calls`` entry
    on an assistant message is followed by a matching ``tool`` message —
    required by the chat-completion contract."""
    parts = [
        _user_part(1, "do A"),
        _agent_text_part(2, "trying"),
        _tool_request_part(3, call_id="tc_orphan", tool_name="do_a", args={}, status="failed_partial"),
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
    provenance = {
        "provider": "anthropic",
        "model": "anthropic/claude-sonnet-4-6",
        "transport": "chat",
    }
    parts = [
        _user_part(1, "explain"),
        _agent_text_part(
            2,
            "here is my answer",
            final=True,
            thinking_blocks=blocks,
            reasoning_provenance=provenance,
        ),
    ]
    history = build_sub_agent_scoped_history(parts)
    assert [m["role"] for m in history] == ["user", "assistant"]
    asst = history[1]
    assert asst.get("thinking_blocks") == blocks
    assert asst.get(REASONING_PROVENANCE_KEY) == provenance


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


@pytest.mark.parametrize("persisted_items", [_REASONING_ITEMS_PAYLOAD, None], ids=["persisted", "absent"])
def test_rebuild_carries_reasoning_items_only_when_the_row_persisted_them(persisted_items):
    """The OpenAI encrypted reasoning payload persisted on the iteration's
    first tool_request row re-attaches to the rebuilt assistant tool turn so
    a non-chained Responses request can replay it — and the field stays absent
    when the row carried none, rather than appearing empty."""
    extra_metadata = _artifact(reasoning_items=persisted_items) if persisted_items is not None else None
    parts = [
        _user_part(1, "look this up"),
        _agent_text_part(2, ""),
        _tool_request_part(3, call_id="tc_1", tool_name="search", args={"q": "x"}, extra_metadata=extra_metadata),
        _tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _agent_text_part(5, "found it", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)

    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]
    tool_turn = history[1]
    assert tool_turn["tool_calls"][0]["id"] == "tc_1"
    assert tool_turn.get("reasoning_items") == persisted_items
    # The final text turn never carries the payload; its reasoning is not replayed.
    assert "reasoning_items" not in history[3]


@pytest.mark.parametrize("persisted_items", [_REASONING_ITEMS_PAYLOAD, None], ids=["persisted", "absent"])
def test_main_rebuilder_carries_reasoning_items_only_when_the_row_persisted_them(persisted_items):
    """Same round-trip through the root-scope ``_HistoryRebuilder``: the
    payload on the turn's first tool_request row lands on the rebuilt
    assistant message ahead of its tool results, and nothing lands when the row
    carried none."""
    from agentflow_core.conversations.history_rebuilder import _HistoryRebuilder

    tool_part = ConversationPartData(
        conversation_id="conv_main",
        id="tc_1",
        part_type="tool_request",
        seq=3,
        call_id="tc_1",
        parent_call_id=None,
        tool_name="search",
        input_data={"q": "x"},
        output_data={"hits": 1},
        error_info=None,
        status="completed",
        extra_metadata=_artifact(reasoning_items=persisted_items) if persisted_items is not None else {},
    )
    rb = _HistoryRebuilder(conversation_id="conv_main", parent_call_id=None, all_parts=[])
    rb._append_assistant_tool_turn([tool_part], None)

    assistant_msg = rb._history[0]
    assert assistant_msg["tool_calls"][0]["id"] == "tc_1"
    assert assistant_msg.get("reasoning_items") == persisted_items
    assert rb._history[1]["tool_call_id"] == "tc_1"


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
            extra_metadata=_artifact(thought_signatures={"tc_1": "sig_1"}),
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
    from agentflow_core.conversations.history_rebuilder import _HistoryRebuilder

    def _part(call_id: str, extra_metadata: dict) -> ConversationPartData:
        return ConversationPartData(
            conversation_id="conv_main",
            id=call_id,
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
        [_part("tc_1", _artifact(thought_signatures={"tc_1": "sig_1"})), _part("tc_2", {})],
        None,
    )
    tool_calls = rb._history[0]["tool_calls"]
    assert tool_calls[0]["provider_specific_fields"] == {"thought_signature": "sig_1"}
    assert "provider_specific_fields" not in tool_calls[1]


def test_rebuild_marks_injected_parent_continuation_user_message():
    """A durably-replayed parent-agent continuation must carry the
    hydration-retention marker so the eviction sweep does not treat it as a
    fresh user turn (matching the live-injected dict)."""
    from agentflow_core.context.message_roles import INJECTED_CONTINUATION_KEY
    from agentflow_core.conversations.history_rebuilder import _HistoryRebuilder

    injected = ConversationPartData(
        id="inject_1",
        conversation_id=CONV,
        part_type="user",
        seq=7,
        content="keep going",
        parent_call_id=SUB_CALL_ID,
        root_call_id=ROOT_CALL_ID,
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
        extra_metadata={"injected": True, "message_kind": "parent_agent_message"},
    )
    plain = _user_part(1, "real user turn")

    rb = _HistoryRebuilder(conversation_id=CONV, parent_call_id=SUB_CALL_ID, all_parts=[])
    rb._append_user_message(injected)
    rb._append_user_message(plain)

    assert rb._history[0].get(INJECTED_CONTINUATION_KEY) is True
    assert INJECTED_CONTINUATION_KEY not in rb._history[1]


# ---------------------------------------------------------------------------
# Root-scope ``_HistoryRebuilder`` reasoning round-trip (item 1 fix) and
# cross-scope assembly parity (item 2 unification).
#
# Root-scope rows are emitted by the live path with ``parent_call_id=None`` for
# the root agent's user/text/reasoning rows, and tool rows are direct children
# of the root agent call (``parent_call_id == root_call_id == agent call_id``).
# The metadata keys mirror the writers exactly: ``thinking_blocks`` on the
# agent_text row for text turns or the first tool_request row for tool-only
# turns, ``reasoning_items`` on the turn's first tool_request row, and
# ``thought_signature`` per tool_request row (tool_executor.py).
# ---------------------------------------------------------------------------


_ROOT_AGENT_CALL = "root_agent_call"


def _root_user_part(seq: int, content: str, *, started_at: datetime | None = None) -> ConversationPartData:
    return ConversationPartData(
        id=f"root_user_{seq}",
        conversation_id=CONV,
        part_type="user",
        seq=seq,
        content=content,
        parent_call_id=None,
        root_call_id=ROOT_CALL_ID,
        started_at=started_at or datetime.now(timezone.utc).replace(tzinfo=None),
    )


def _root_agent_text_part(
    seq: int,
    content: str,
    *,
    final: bool = False,
    thinking_blocks: list[dict] | None = None,
    reasoning_provenance: dict | None = None,
    reasoning_items: dict | None = None,
) -> ConversationPartData:
    extra: dict = {}
    if final:
        extra["final_response"] = True
    if thinking_blocks or reasoning_items:
        extra.update(
            _artifact(provenance=reasoning_provenance, thinking_blocks=thinking_blocks, reasoning_items=reasoning_items)
        )
    return ConversationPartData(
        id=f"root_agent_text_{seq}",
        conversation_id=CONV,
        part_type="agent_text",
        seq=seq,
        content=content,
        call_id=_ROOT_AGENT_CALL,
        parent_call_id=None,
        root_call_id=ROOT_CALL_ID,
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
        extra_metadata=extra,
    )


def _root_agent_reasoning_part(seq: int, content: str) -> ConversationPartData:
    return ConversationPartData(
        id=f"root_agent_reasoning_{seq}",
        conversation_id=CONV,
        part_type="agent_reasoning",
        seq=seq,
        content=content,
        call_id=_ROOT_AGENT_CALL,
        parent_call_id=None,
        root_call_id=ROOT_CALL_ID,
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def _root_tool_request_part(
    seq: int,
    *,
    call_id: str,
    tool_name: str,
    args: dict,
    extra_metadata: dict | None = None,
    status: str = "completed",
) -> ConversationPartData:
    return ConversationPartData(
        id=call_id,
        conversation_id=CONV,
        part_type="tool_request",
        seq=seq,
        call_id=call_id,
        parent_call_id=_ROOT_AGENT_CALL,
        root_call_id=_ROOT_AGENT_CALL,
        tool_name=tool_name,
        input_data=args,
        status=status,
        extra_metadata=extra_metadata or {},
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def _root_tool_response_part(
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
        parent_call_id=_ROOT_AGENT_CALL,
        root_call_id=_ROOT_AGENT_CALL,
        tool_name=tool_name,
        output_data=output,
        status="completed",
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def _rebuild_root(parts: list[ConversationPartData]) -> list[dict]:
    from agentflow_core.conversations.history_rebuilder import _HistoryRebuilder

    rb = _HistoryRebuilder(conversation_id=CONV, parent_call_id=None, all_parts=parts)
    return rb.run()


# Root and sub-agent scopes rebuild the same logical turns through different
# entry points and part builders. Behaviour that must hold in both is written
# once and parametrized over this table rather than copied per scope.
_SCOPES = {
    "root": SimpleNamespace(
        rebuild=_rebuild_root,
        user=_root_user_part,
        agent_text=_root_agent_text_part,
        agent_reasoning=_root_agent_reasoning_part,
        tool_request=_root_tool_request_part,
        tool_response=_root_tool_response_part,
    ),
    "sub_agent": SimpleNamespace(
        rebuild=build_sub_agent_scoped_history,
        user=_user_part,
        agent_text=_agent_text_part,
        agent_reasoning=_agent_reasoning_part,
        tool_request=_tool_request_part,
        tool_response=_tool_response_part,
    ),
}


def test_sub_agent_rebuilder_filters_hidden_compaction_context_marker():
    from agentflow_core.conversations.history_rebuilder import _HistoryRebuilder

    parts = [
        _user_part(1, "sub-agent question"),
        _system_event_part(
            2,
            system_event_block("history_compacted", "use search_past_conversations"),
            show_in_timeline=False,
        ),
        _system_event_part(
            3,
            system_event_block("history_compacted_visible", "Compacted 3 earlier messages into a summary"),
        ),
    ]

    history = _HistoryRebuilder(conversation_id=CONV, parent_call_id=SUB_CALL_ID, all_parts=parts).run()

    rendered = "\n".join(str(message.get("content") or "") for message in history)
    assert "<history_compacted>" not in rendered
    assert "search_past_conversations" not in rendered
    assert "<history_compacted_visible>" in rendered


def test_sub_agent_replays_only_the_last_artifact_validation_result_of_each_invocation():
    """Fails when a resumed sub-agent loses why its inline artifact was rejected, or replays superseded results."""

    def validation(seq: int, issue: str, parent_call_id: str) -> ConversationPartData:
        event = build_system_event(
            kind=SystemEventKind.ARTIFACT_VALIDATION, trigger_display="Artifact validation failed", body=issue
        )
        part = _system_event_part(seq, event.content, show_in_timeline=False)
        part.extra_metadata = event.extra_metadata
        part.parent_call_id = parent_call_id
        return part

    other_event = _system_event_part(4, system_event_block("artifact_summary", "saved"), show_in_timeline=False)

    history = build_sub_agent_scoped_history(
        [
            _user_part(1, "Make a canvas"),
            validation(2, "first attempt: script tag", SUB_CALL_ID),
            validation(3, "second attempt: iframe tag", SUB_CALL_ID),
            other_event,
            _agent_text_part(5, "Here it is.", final=True),
            validation(6, "later invocation: style tag", "subagent_call_43"),
        ]
    )

    assert [message["role"] for message in history] == ["user", "user", "assistant", "user"]
    assert "second attempt: iframe tag" in history[1]["content"] and history[1][SEQ_KEY] == 3
    assert "later invocation: style tag" in history[3]["content"]
    assert "first attempt" not in json.dumps(history)


def test_root_rebuilder_round_trips_all_reasoning_on_interrupted_tool_turn():
    """A root-scope tool turn must carry thinking_blocks + reasoning_content +
    reasoning_items + per-call thought_signature exactly as the live in-memory
    assistant message does (tool_executor.py:541-558), so an interrupted
    Anthropic extended-thinking turn replays its signed blocks on the next
    chained call instead of dropping them."""
    blocks = [{"type": "thinking", "thinking": "deciding", "signature": "sig_anthropic"}]
    parts = [
        _root_user_part(1, "look it up"),
        _root_agent_reasoning_part(2, "I should search first"),
        _root_agent_text_part(3, "Let me search"),
        _root_tool_request_part(
            4,
            call_id="tc_1",
            tool_name="search",
            args={"q": "x"},
            extra_metadata=_artifact(
                thinking_blocks=blocks,
                reasoning_items=_REASONING_ITEMS_PAYLOAD,
                thought_signatures={"tc_1": "sig_gemini"},
            ),
        ),
        _root_tool_response_part(5, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _root_agent_text_part(6, "found it", final=True),
    ]
    history = _rebuild_root(parts)

    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]
    tool_turn = history[1]
    assert tool_turn["tool_calls"][0]["id"] == "tc_1"
    # All four provider-specific reasoning carriers round-trip.
    assert tool_turn["thinking_blocks"] == blocks
    assert tool_turn["reasoning_content"] == "I should search first"
    assert tool_turn["reasoning_items"] == _REASONING_ITEMS_PAYLOAD
    assert tool_turn["tool_calls"][0]["provider_specific_fields"] == {"thought_signature": "sig_gemini"}


def test_root_and_sub_agent_rebuilders_restore_signed_blocks_from_tool_only_turn():
    """A tool-only provider turn persists signed blocks on its request row."""
    blocks = [{"type": "thinking", "thinking": "deciding", "signature": "sig_tool_only"}]
    metadata = _artifact(thinking_blocks=blocks)
    root_parts = [
        _root_user_part(1, "look it up"),
        _root_tool_request_part(
            2,
            call_id="tc_tool_only",
            tool_name="search",
            args={"q": "x"},
            extra_metadata=metadata,
        ),
        _root_tool_response_part(3, call_id="tc_tool_only", tool_name="search", output={"hits": 1}),
    ]
    sub_parts = [
        _user_part(1, "look it up"),
        _tool_request_part(
            2,
            call_id="tc_tool_only",
            tool_name="search",
            args={"q": "x"},
            extra_metadata=metadata,
        ),
        _tool_response_part(3, call_id="tc_tool_only", tool_name="search", output={"hits": 1}),
    ]

    root_assistant = _rebuild_root(root_parts)[1]
    sub_assistant = build_sub_agent_scoped_history(sub_parts)[1]

    assert "content" not in root_assistant
    assert root_assistant["thinking_blocks"] == blocks
    assert "content" not in sub_assistant
    assert sub_assistant["thinking_blocks"] == blocks


def test_root_and_sub_agent_rebuilders_carry_reasoning_provenance_for_signed_blocks():
    """Rebuilt signed blocks must identify the exact provider/model transport."""
    blocks = [{"type": "thinking", "thinking": "deciding", "signature": "sig_tool_only"}]
    provenance = {
        "provider": "anthropic",
        "model": "anthropic/claude-sonnet-4-6",
        "transport": "chat",
    }
    metadata = _artifact(provenance=provenance, thinking_blocks=blocks)
    root_parts = [
        _root_user_part(1, "look it up"),
        _root_tool_request_part(
            2,
            call_id="tc_provenance",
            tool_name="search",
            args={"q": "x"},
            extra_metadata=metadata,
        ),
        _root_tool_response_part(3, call_id="tc_provenance", tool_name="search", output={"hits": 1}),
    ]
    sub_parts = [
        _user_part(1, "look it up"),
        _tool_request_part(
            2,
            call_id="tc_provenance",
            tool_name="search",
            args={"q": "x"},
            extra_metadata=metadata,
        ),
        _tool_response_part(3, call_id="tc_provenance", tool_name="search", output={"hits": 1}),
    ]

    root_assistant = _rebuild_root(root_parts)[1]
    sub_assistant = build_sub_agent_scoped_history(sub_parts)[1]

    assert root_assistant[REASONING_PROVENANCE_KEY] == provenance
    assert sub_assistant[REASONING_PROVENANCE_KEY] == provenance


def test_rebuilders_read_only_the_stored_reasoning_artifact():
    """Reasoning is read from ``reasoning_artifact`` alone; migration 0389 rewrote the earlier keys."""
    blocks = [{"type": "thinking", "thinking": "old", "signature": "sig_old"}]
    root_parts = [
        _root_user_part(1, "look it up"),
        _root_tool_request_part(
            2,
            call_id="tc_legacy",
            tool_name="search",
            args={"q": "x"},
            extra_metadata={"thinking_blocks": blocks},
        ),
    ]
    sub_parts = [
        _user_part(1, "look it up"),
        _agent_text_part(2, "answer").model_copy(update={"extra_metadata": {"thinking_blocks": blocks}}),
    ]

    root_assistant = _rebuild_root(root_parts)[1]
    sub_assistant = build_sub_agent_scoped_history(sub_parts)[1]

    for assistant in (root_assistant, sub_assistant):
        assert "thinking_blocks" not in assistant
        assert REASONING_PROVENANCE_KEY not in assistant


def test_root_rebuilder_round_trips_thinking_blocks_on_final_text_turn():
    """Signed thinking blocks on a final (no-tool) text turn round-trip too."""
    blocks = [{"type": "thinking", "thinking": "answer", "signature": "sig_final"}]
    provenance = {
        "provider": "anthropic",
        "model": "anthropic/claude-sonnet-4-6",
        "transport": "chat",
    }
    parts = [
        _root_user_part(1, "explain"),
        _root_agent_reasoning_part(2, "weighing it"),
        _root_agent_text_part(
            3,
            "here is the answer",
            final=True,
            thinking_blocks=blocks,
            reasoning_provenance=provenance,
        ),
    ]
    history = _rebuild_root(parts)
    assert [m["role"] for m in history] == ["user", "assistant"]
    asst = history[1]
    assert asst["content"] == "here is the answer"
    assert asst["thinking_blocks"] == blocks
    assert asst[REASONING_PROVENANCE_KEY] == provenance
    assert asst["reasoning_content"] == "weighing it"


def test_root_rebuilder_omits_reasoning_fields_when_absent():
    parts = [
        _root_user_part(1, "ping"),
        _root_agent_text_part(2, "pong", final=True),
    ]
    history = _rebuild_root(parts)
    asst = history[1]
    assert "thinking_blocks" not in asst
    assert "reasoning_content" not in asst
    assert "reasoning_items" not in asst


def test_root_and_sub_agent_scopes_assemble_identical_turns():
    """Both rebuilders must produce the same assistant/tool turn shape for the
    same logical parts, modulo scope-specific parentage/scoping. The only
    differences allowed are the part identities; the reconstructed messages
    (roles, content, tool_calls, and all reasoning carriers) must match."""
    blocks = [{"type": "thinking", "thinking": "t", "signature": "s"}]
    reasoning_meta = {"reasoning_items": _REASONING_ITEMS_PAYLOAD, "thought_signature": "g"}

    # Pin one send time on both scopes' user parts: the ``<sent_at/>`` anchor is
    # derived from it, so a shared instant is what makes the two scopes
    # comparable byte-for-byte instead of only within the same wall-clock second.
    sent_at = datetime(2026, 4, 20, 14, 30, 5)

    root_parts = [
        _root_user_part(1, "do it", started_at=sent_at),
        _root_agent_reasoning_part(2, "plan"),
        _root_agent_text_part(3, "working", thinking_blocks=blocks),
        _root_tool_request_part(4, call_id="tc_1", tool_name="search", args={"q": "x"}, extra_metadata=reasoning_meta),
        _root_tool_response_part(5, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _root_agent_text_part(6, "done", final=True),
    ]
    sub_parts = [
        _user_part(1, "do it", started_at=sent_at),
        _agent_reasoning_part(2, "plan"),
        _agent_text_part(3, "working", thinking_blocks=blocks),
        _tool_request_part(4, call_id="tc_1", tool_name="search", args={"q": "x"}, extra_metadata=reasoning_meta),
        _tool_response_part(5, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _agent_text_part(6, "done", final=True),
    ]

    root_history = _rebuild_root(root_parts)
    sub_history = build_sub_agent_scoped_history(sub_parts)

    # Same number and ordering of messages.
    assert [m["role"] for m in root_history] == [m["role"] for m in sub_history]
    # Assistant + tool turn assembly must be byte-identical.
    root_turns = [m for m in root_history if m["role"] != "user"]
    sub_turns = [m for m in sub_history if m["role"] != "user"]
    assert root_turns == sub_turns
    # The user turns too: both scopes route through the one shared stamper, so
    # the same part renders the same anchor bytes in either scope. A second
    # implementation in either rebuilder would show up right here.
    root_user = next(m for m in root_history if m["role"] == "user")
    sub_user = next(m for m in sub_history if m["role"] == "user")
    assert root_user["content"] == sub_user["content"]
    assert root_user["content"] == (
        '<turn_context>\n<sent_at utc="2026-04-20T14:30:05+00:00"/>\n</turn_context>\n\ndo it'
    )


def test_interrupted_tool_placeholder_identical_across_scopes():
    """A tool_request with no matching tool_response yields the same informative
    placeholder content in both the root and sub-agent scopes."""
    from agentflow_core.conversations.history_rebuilder import _INTERRUPTED_TOOL_PLACEHOLDER

    root_parts = [
        _root_user_part(1, "do A"),
        _root_agent_text_part(2, "trying"),
        _root_tool_request_part(3, call_id="tc_orphan", tool_name="do_a", args={}, status="failed_partial"),
        # No matching tool_response.
        _root_agent_text_part(4, "gave up", final=True),
    ]
    sub_parts = [
        _user_part(1, "do A"),
        _agent_text_part(2, "trying"),
        _tool_request_part(3, call_id="tc_orphan", tool_name="do_a", args={}, status="failed_partial"),
        _agent_text_part(4, "gave up", final=True),
    ]

    root_history = _rebuild_root(root_parts)
    sub_history = build_sub_agent_scoped_history(sub_parts)

    root_tool = next(m for m in root_history if m["role"] == "tool")
    sub_tool = next(m for m in sub_history if m["role"] == "tool")
    assert root_tool["content"] == _INTERRUPTED_TOOL_PLACEHOLDER
    assert sub_tool["content"] == _INTERRUPTED_TOOL_PLACEHOLDER
    assert root_tool["content"] == sub_tool["content"]


def test_completed_tool_without_response_row_uses_marker_across_scopes():
    root_parts = [
        _root_user_part(1, "do A"),
        _root_agent_text_part(2, "trying"),
        _root_tool_request_part(3, call_id="tc_empty", tool_name="do_a", args={}),
        # No matching tool_response, but the request itself reached completed.
        _root_agent_text_part(4, "done", final=True),
    ]
    sub_parts = [
        _user_part(1, "do A"),
        _agent_text_part(2, "trying"),
        _tool_request_part(3, call_id="tc_empty", tool_name="do_a", args={}),
        _agent_text_part(4, "done", final=True),
    ]

    root_history = _rebuild_root(root_parts)
    sub_history = build_sub_agent_scoped_history(sub_parts)

    root_tool = next(m for m in root_history if m["role"] == "tool")
    sub_tool = next(m for m in sub_history if m["role"] == "tool")
    expected = {
        "status": "completed",
        "result": None,
        "note": "Tool 'do_a' completed without returning any output.",
    }
    assert root_tool["content"] == sub_tool["content"]
    assert json.loads(root_tool["content"]) == expected


# ---------------------------------------------------------------------------
# Regression: duplicate-call_id tool_request rows in the root scope (finding 1).
# A benign persistence retry writes the same call_id twice (distinct row ids).
# Left unmerged, the root rebuild emits two identical tool_call ids and
# ``_validate_integrity`` strips the whole assistant turn + its result. The root
# path must dedup duplicate-call_id rows (keep latest) so one tool_call + one
# result survive, matching the sub-agent rebuild.
# ---------------------------------------------------------------------------


def _root_tool_request_part_with_id(
    seq: int,
    *,
    row_id: str,
    call_id: str,
    tool_name: str,
    args: dict,
) -> ConversationPartData:
    return ConversationPartData(
        id=row_id,
        conversation_id=CONV,
        part_type="tool_request",
        seq=seq,
        call_id=call_id,
        parent_call_id=_ROOT_AGENT_CALL,
        root_call_id=_ROOT_AGENT_CALL,
        tool_name=tool_name,
        input_data=args,
        status="completed",
        extra_metadata={},
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def test_root_rebuilder_dedups_duplicate_call_id_tool_requests():
    """Two tool_request rows sharing a call_id (persistence retry) collapse to a
    single tool_call + single result; the assistant tool turn survives."""
    parts = [
        _root_user_part(1, "look it up"),
        _root_agent_text_part(2, "searching"),
        _root_tool_request_part_with_id(3, row_id="treq_a", call_id="tc_1", tool_name="search", args={"q": "x"}),
        _root_tool_request_part_with_id(4, row_id="treq_b", call_id="tc_1", tool_name="search", args={"q": "x"}),
        _root_tool_response_part(5, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _root_agent_text_part(6, "found it", final=True),
    ]
    history = _rebuild_root(parts)

    # The whole tool turn must survive — not be stripped by the duplicate-id branch.
    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]
    tool_turn = history[1]
    assert [tc["id"] for tc in tool_turn["tool_calls"]] == ["tc_1"]
    tool_msgs = [m for m in history if m["role"] == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["tool_call_id"] == "tc_1"
    assert history[3]["content"] == "found it"


def test_root_rebuilder_dedup_keeps_latest_duplicate_row():
    """When duplicate-call_id rows differ in payload, the latest row wins (the
    args from the retried row are used), matching ``_index_request_response_pairs``."""
    parts = [
        _root_user_part(1, "look it up"),
        _root_agent_text_part(2, "searching"),
        _root_tool_request_part_with_id(3, row_id="treq_a", call_id="tc_1", tool_name="search", args={"q": "stale"}),
        _root_tool_request_part_with_id(4, row_id="treq_b", call_id="tc_1", tool_name="search", args={"q": "fresh"}),
        _root_tool_response_part(5, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _root_agent_text_part(6, "found it", final=True),
    ]
    history = _rebuild_root(parts)
    tool_turn = history[1]
    assert len(tool_turn["tool_calls"]) == 1
    args = json.loads(tool_turn["tool_calls"][0]["function"]["arguments"])
    assert args == {"q": "fresh"}


# ---------------------------------------------------------------------------
# Regression: sub-agent pre-tool reasoning with no agent_text row (finding 2).
# An iteration with agent_reasoning + tool_request but NO agent_text must attach
# the reasoning to THIS tool-calling assistant, not the next (final) message.
# ---------------------------------------------------------------------------


def test_sub_agent_reasoning_without_text_attaches_to_tool_turn():
    parts = [
        _user_part(1, "do it"),
        _agent_reasoning_part(2, "pre-tool reasoning for this iteration"),
        _tool_request_part(3, call_id="tc_1", tool_name="search", args={"q": "x"}),
        _tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _agent_text_part(5, "final answer", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)

    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]
    tool_turn = history[1]
    assert "tool_calls" in tool_turn
    assert tool_turn["reasoning_content"] == "pre-tool reasoning for this iteration"
    # The final answer message must NOT inherit the pre-tool reasoning.
    final = history[3]
    assert final["content"] == "final answer"
    assert "reasoning_content" not in final


@pytest.mark.parametrize("text_before_summary", [False, True])
def test_root_and_sub_agent_attach_pretool_reasoning_identically(text_before_summary):
    """The root rebuild already attaches pre-tool reasoning (no agent_text) to
    the tool turn; the sub-agent rebuild must now match it."""
    root_parts = [
        _root_user_part(1, "do it"),
        _root_agent_reasoning_part(2, "thinking before tools"),
        _root_tool_request_part(3, call_id="tc_1", tool_name="search", args={"q": "x"}),
        _root_tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _root_agent_text_part(5, "done", final=True),
    ]
    sub_parts = [
        _user_part(1, "do it"),
        _agent_reasoning_part(2, "thinking before tools"),
        _tool_request_part(3, call_id="tc_1", tool_name="search", args={"q": "x"}),
        _tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _agent_text_part(5, "done", final=True),
    ]
    if text_before_summary:
        for parts in (root_parts, sub_parts):
            for part in parts[1:]:
                part.seq += 1
        root_parts.insert(1, _root_agent_text_part(2, "Using a tool."))
        sub_parts.insert(1, _agent_text_part(2, "Using a tool."))
    root_history = _rebuild_root(root_parts)
    sub_history = build_sub_agent_scoped_history(sub_parts)
    root_turns = [m for m in root_history if m["role"] != "user"]
    sub_turns = [m for m in sub_history if m["role"] != "user"]
    assert root_turns == sub_turns
    assert root_turns[0]["reasoning_content"] == "thinking before tools"


# ---------------------------------------------------------------------------
# Regression: adjacent agent_text rows each keep their own thinking_blocks
# (finding 3). Two consecutive text rows (no intervening tool/user) are distinct
# provider turns; merging them into one assistant message dropped all but the
# first row's signed blocks → Anthropic 400 on chained replay.
# ---------------------------------------------------------------------------


def test_root_rebuilder_preserves_thinking_blocks_per_adjacent_text_row():
    blocks_a = [{"type": "thinking", "thinking": "a", "signature": "sig_a"}]
    blocks_b = [{"type": "thinking", "thinking": "b", "signature": "sig_b"}]
    parts = [
        _root_user_part(1, "q"),
        _root_agent_text_part(2, "first turn", thinking_blocks=blocks_a),
        _root_agent_text_part(3, "second turn", final=True, thinking_blocks=blocks_b),
    ]
    history = _rebuild_root(parts)

    # Each distinct provider turn is its own assistant message carrying its own
    # signed thinking blocks — not a merged "first turn\n\nsecond turn".
    assert [m["role"] for m in history] == ["user", "assistant", "assistant"]
    assert history[1]["content"] == "first turn"
    assert history[1]["thinking_blocks"] == blocks_a
    assert history[2]["content"] == "second turn"
    assert history[2]["thinking_blocks"] == blocks_b


# ---------------------------------------------------------------------------
# Regression: a reasoning-only final turn (finding 4). An agent_reasoning row
# with no following agent_text and no tool calls must still emit an assistant
# message carrying the reasoning instead of dropping it.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scope", list(_SCOPES.values()), ids=list(_SCOPES))
def test_reasoning_only_final_turn_is_emitted_in_every_scope(scope):
    parts = [
        scope.user(1, "explain"),
        scope.agent_text(2, "let me think"),
        scope.tool_request(3, call_id="tc_1", tool_name="search", args={"q": "x"}),
        scope.tool_response(4, call_id="tc_1", tool_name="search", output={"hits": 1}),
        scope.agent_reasoning(5, "final reasoning with no text body"),
    ]
    history = scope.rebuild(parts)

    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]
    assert history[3]["reasoning_content"] == "final reasoning with no text body"


# ---------------------------------------------------------------------------
# Rebuild-fidelity fixes: tool-less reasoning_items, None-seq chronology,
# sub-agent result bounding, cross-scope pairing guard.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scope", list(_SCOPES.values()), ids=list(_SCOPES))
def test_rebuild_round_trips_reasoning_items_on_tool_less_final_turn(scope):
    """A tool-LESS final OpenAI turn that emitted encrypted reasoning items
    persists them on its ``agent_text`` row (no tool_request row exists to
    carry them). The rebuild must re-attach them to the standalone assistant
    message so a non-chained Responses request replays them."""
    parts = [
        scope.user(1, "answer directly"),
        scope.agent_text(2, "the answer is 42", final=True, reasoning_items=_REASONING_ITEMS_PAYLOAD),
    ]
    history = scope.rebuild(parts)

    assert [m["role"] for m in history] == ["user", "assistant"]
    final = history[1]
    assert "tool_calls" not in final
    assert final["content"] == "the answer is 42"
    assert final["reasoning_items"] == _REASONING_ITEMS_PAYLOAD


def test_root_rebuild_none_seq_part_does_not_jump_ahead_of_real_seq_parts():
    """A part with no integer ``seq`` must fall back to its persisted position
    (started_at / original order), NOT collapse to 0 and sort ahead of every
    real-seq message — which would scramble chronology."""
    # ``seq`` is a required int on ``ConversationPartData``; a None-seq row only
    # arises transiently before a seq is assigned. ``model_construct`` bypasses
    # validation to mirror that row exactly as the rebuilder duck-types it.
    none_seq_text = ConversationPartData.model_construct(
        id="root_agent_text_none",
        conversation_id=CONV,
        part_type="agent_text",
        seq=None,
        content="trailing thought",
        call_id=_ROOT_AGENT_CALL,
        parent_call_id=None,
        root_call_id=ROOT_CALL_ID,
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
        enrichment_data=None,
        extra_metadata={"final_response": True},
    )
    parts = [
        _root_user_part(1, "first user turn"),
        _root_agent_text_part(2, "first answer"),
        none_seq_text,
    ]
    history = _rebuild_root(parts)

    # The None-seq trailing row must stay LAST, not leapfrog the user turn.
    # (Root user turns are wrapped with a datetime reminder, so match loosely.)
    assert [m["role"] for m in history] == ["user", "assistant", "assistant"]
    assert "first user turn" in history[0]["content"]
    assert history[1]["content"] == "first answer"
    assert history[-1]["content"] == "trailing thought"


def test_sub_agent_rebuild_bounds_oversized_tool_result_like_live_path():
    """A large sub-agent tool result must be size-bounded on rebuild exactly as
    the live ``ToolExecutor`` bounds it — a plain ``json.dumps`` would replay a
    full-size result the model never saw live."""
    from agentflow_core.tool_results.result_bounding import STORED_RESULT_MAX_CHARS

    huge = "x" * (STORED_RESULT_MAX_CHARS * 3)
    parts = [
        _user_part(1, "fetch a lot"),
        _agent_text_part(2, ""),
        _tool_request_part(3, call_id="tc_1", tool_name="bigfetch", args={}),
        _tool_response_part(4, call_id="tc_1", tool_name="bigfetch", output={"blob": huge}),
        _agent_text_part(5, "done", final=True),
    ]
    history = build_sub_agent_scoped_history(parts)
    tool_msg = next(m for m in history if m["role"] == "tool")
    # Bounded well under a raw json.dumps of the 3x-oversized payload.
    assert len(tool_msg["content"]) < len(huge)
    assert "truncated" in tool_msg["content"]


def test_root_rebuild_admits_tool_response_by_same_anchor_as_request():
    """Guard for cross-scope tool pairing: a tool_request admitted into root
    scope must bring its tool_response with it (both share parent_call_id +
    root_call_id, so the scoping anchor that admits the request also admits the
    response). Confirms ``_validate_integrity`` does not strip a valid turn for
    a request whose response was excluded by scoping.

    Investigated for the rebuild-fidelity work: NOT reproducible, because
    ``complete_execution_part_atomic`` copies the request row's
    parent_call_id/root_call_id onto the response row verbatim. Kept as a
    regression guard."""
    parts = [
        _root_user_part(1, "deep"),
        _root_agent_text_part(2, ""),
        _root_tool_request_part(3, call_id="tc_1", tool_name="search", args={"q": "x"}),
        _root_tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": 1}),
        _root_agent_text_part(5, "done", final=True),
    ]
    history = _rebuild_root(parts)
    roles = [m["role"] for m in history]
    # The tool turn survives: assistant-with-tool_calls + its tool result.
    assert "tool" in roles
    assistant_with_tools = next(m for m in history if m["role"] == "assistant" and m.get("tool_calls"))
    assert assistant_with_tools["tool_calls"][0]["id"] == "tc_1"
    tool_msg = next(m for m in history if m["role"] == "tool")
    assert tool_msg["tool_call_id"] == "tc_1"


# ---------------------------------------------------------------------------
# Cached-tool-result summaries in the scoped rebuild (B6).
#
# A ``cache=`` tool persists its compact domain summary under
# ``extra_metadata[CACHED_TOOL_RESULT_KEY]``. The root rebuild renders that
# summary instead of the full ``output_data`` and re-attaches it as a sidecar so
# hydration retention leaves it alone. A re-delegated sub-agent replaying its own
# scoped history needs the identical treatment, or it re-inlines the whole
# payload and then loses the summary (with its ``cr_`` cache reference) to
# eviction one user turn later.
# ---------------------------------------------------------------------------


_CACHED_SUMMARY = {
    "summary": "s" * 6000,
    "cache_id": "cr_transcript42",
    "result_type": "youtube_transcript",
}


def test_scoped_rebuild_renders_cached_summary_and_attaches_marker():
    parts = [
        _user_part(1, "research the market"),
        _agent_text_part(2, "Researching..."),
        _tool_request_part(3, call_id="tc_1", tool_name="get_youtube_transcript", args={"video_id": "market"}),
        _tool_response_part(
            4,
            call_id="tc_1",
            tool_name="get_youtube_transcript",
            output={"transcript": "f" * 40000},
            extra_metadata={CACHED_TOOL_RESULT_KEY: _CACHED_SUMMARY},
        ),
        _agent_text_part(5, "Done.", final=True),
    ]

    history = build_sub_agent_scoped_history(parts)

    tool_msg = next(m for m in history if m["role"] == "tool")
    assert json.loads(tool_msg["content"]) == _CACHED_SUMMARY
    assert "f" * 100 not in tool_msg["content"]
    assert tool_msg[CACHED_TOOL_RESULT_KEY] == _CACHED_SUMMARY


def test_scoped_rebuilt_cached_summary_survives_hydration_eviction(monkeypatch):
    monkeypatch.setattr(tool_registry, "is_evictable", lambda *_args: True)
    parts = [
        _user_part(1, "research the market"),
        _agent_text_part(2, "Researching..."),
        _tool_request_part(3, call_id="tc_1", tool_name="get_youtube_transcript", args={"video_id": "market"}),
        _tool_response_part(
            4,
            call_id="tc_1",
            tool_name="get_youtube_transcript",
            output={"transcript": "f" * 40000},
            extra_metadata={CACHED_TOOL_RESULT_KEY: _CACHED_SUMMARY},
        ),
        _agent_text_part(5, "Done.", final=True),
        # Three further delegations age the tool result past the hydration TTL.
        _user_part(6, "now the competitors"),
        _user_part(7, "now pricing"),
        _user_part(8, "now the summary"),
    ]

    history = build_sub_agent_scoped_history(parts)
    tool_msg = next(m for m in history if m["role"] == "tool")
    original_content = tool_msg["content"]
    # The result is large enough and old enough that eviction would fire without
    # the marker, so the assertion below is not vacuous.
    assert len(original_content) >= 5000

    assert stale_tool_results(history) == []

    surviving = next(m for m in history if m["role"] == "tool")
    assert surviving["content"] == original_content
    assert "cr_transcript42" in surviving["content"]


def test_scoped_rebuild_without_cached_metadata_renders_output_data_and_no_marker():
    parts = [
        _user_part(1, "search for X"),
        _agent_text_part(2, "Searching..."),
        _tool_request_part(3, call_id="tc_1", tool_name="search", args={"query": "X"}),
        _tool_response_part(4, call_id="tc_1", tool_name="search", output={"hits": ["a", "b"]}),
        _agent_text_part(5, "Found 2.", final=True),
    ]

    history = build_sub_agent_scoped_history(parts)

    tool_msg = next(m for m in history if m["role"] == "tool")
    assert json.loads(tool_msg["content"]) == {"hits": ["a", "b"]}
    assert CACHED_TOOL_RESULT_KEY not in tool_msg


def test_scoped_rebuild_empty_cached_metadata_falls_back_to_output_data():
    """An empty ``cached_tool_result`` is an absence, not a summary — the scoped
    path falls through to ``output_data`` and attaches no marker, matching the
    root contract pinned by
    ``test_root_rebuild_empty_cached_tool_result_falls_back_to_output_data``."""
    parts = [
        _user_part(1, "search for X"),
        _agent_text_part(2, "Searching..."),
        _tool_request_part(3, call_id="tc_1", tool_name="search", args={"query": "X"}),
        _tool_response_part(
            4,
            call_id="tc_1",
            tool_name="search",
            output={"hits": ["a", "b"]},
            extra_metadata={CACHED_TOOL_RESULT_KEY: {}},
        ),
        _agent_text_part(5, "Found 2.", final=True),
    ]

    history = build_sub_agent_scoped_history(parts)

    tool_msg = next(m for m in history if m["role"] == "tool")
    assert json.loads(tool_msg["content"]) == {"hits": ["a", "b"]}
    assert CACHED_TOOL_RESULT_KEY not in tool_msg
