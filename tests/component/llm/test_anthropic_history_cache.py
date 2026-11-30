"""Unit tests for ``_apply_anthropic_history_cache`` and its helpers.

The history-cache helper places up to two sliding ``cache_control`` breakpoints
over the conversation history in a single backward pass:

* a **prior-turn** breakpoint on the last stable non-user message before the
  active turn, so Anthropic caches the whole history up to turn N-1; and
* an **intermediate** breakpoint ~18 content blocks earlier, so a tool-heavy
  turn (which can append ~20 ``tool_use``/``tool_result`` blocks at once) cannot
  push the prior-turn breakpoint outside Anthropic's 20-content-block cache
  lookback window. With two anchors ~18 blocks apart the chain tolerates a
  per-turn growth of up to ~36 blocks before both reads miss.

Enabled by default; ``ANTHROPIC_PRIOR_TURN_CACHE=0`` disables it. The prior-turn
breakpoint slides forward one turn per request (each new position is a billed
cache write), so it is gated on a minimum completed-user-turn count
(``ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS``, default 4). The marking-mechanics
tests pin that threshold to 1 via ``_enable_prior_turn`` so they exercise the
walk in isolation; the gating behavior has its own tests.
"""

from __future__ import annotations

from typing import Any

import pytest

from framework.llm._prompt_cache import (
    _apply_anthropic_history_cache,
    _apply_anthropic_prompt_cache,
    _apply_anthropic_tool_cache,
    _content_already_cache_marked,
    _count_message_content_blocks,
    _count_user_turns,
    _is_message_user_role,
    _prior_turn_cache_enabled,
    _prior_turn_cache_min_turns,
    _validate_anthropic_ordered_system_messages,
    resolve_anthropic_cache_ttls,
)
from framework.llm.model_registry import get_model_spec
from framework.models.enums import ACTIVE_TURN_RUNTIME_CONTEXT_KEY, SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings

MODEL = "anthropic/claude-sonnet-4-5-20250929"


@pytest.fixture(autouse=True)
def _short_ttl(monkeypatch):
    """Pin short TTL so cache-control assertions stay deterministic even if the
    project-wide default flips. These tests assert the marker shape
    (``{"type": "ephemeral"}``) — pinning 5m keeps that stable.
    """
    configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="5m")
    yield


@pytest.fixture()
def _enable_prior_turn(monkeypatch):
    """Enable history caching and lower the min-turn gate to 1 so fixtures
    don't need four real user turns to place the prior-turn breakpoint.
    """
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    configure_process_settings(monkeypatch, ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS="1")
    yield


def _marked_indices(messages: list[dict[str, Any]]) -> list[int]:
    return [i for i, m in enumerate(messages) if _content_already_cache_marked(m.get("content"))]


def _cache_marker_count(content: Any) -> int:
    if not isinstance(content, list):
        return 0
    return sum(1 for part in content if isinstance(part, dict) and "cache_control" in part)


def _total_cache_marker_count(messages: list[dict[str, Any]]) -> int:
    return sum(_cache_marker_count(message.get("content")) for message in messages)


def _block_distance(messages: list[dict[str, Any]], lo_idx: int, hi_idx: int) -> int:
    """Content blocks strictly after ``lo_idx`` up to and including ``hi_idx`` —
    the lookback distance from the ``hi_idx`` breakpoint to the ``lo_idx`` one.
    """
    return sum(_count_message_content_blocks(messages[i]) for i in range(lo_idx + 1, hi_idx + 1))


def _chain(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = _apply_anthropic_prompt_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL))
    return _apply_anthropic_history_cache(out, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL))


# ---------------------------------------------------------------------------
# Feature-flag parsing — history caching defaults ON; explicit off-values off.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["0", "FALSE", "no", "  off  "])
def test_prior_turn_cache_disabled_by_off_values(monkeypatch, value):
    configure_process_settings(monkeypatch, ANTHROPIC_PRIOR_TURN_CACHE=value)
    assert _prior_turn_cache_enabled() is False


@pytest.mark.parametrize("value", ["1", "TRUE", "yes", "  on  "])
def test_prior_turn_cache_enabled_by_truthy_values(monkeypatch, value):
    configure_process_settings(monkeypatch, ANTHROPIC_PRIOR_TURN_CACHE=value)
    assert _prior_turn_cache_enabled() is True


@pytest.mark.parametrize("value", ["", "   "])
def test_prior_turn_cache_enabled_when_empty(monkeypatch, value):
    configure_process_settings(monkeypatch, ANTHROPIC_PRIOR_TURN_CACHE=value)
    assert _prior_turn_cache_enabled() is True


def test_prior_turn_cache_enabled_when_env_unset(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    assert _prior_turn_cache_enabled() is True


@pytest.mark.parametrize("value", ["ture", "1.0"])
def test_prior_turn_cache_invalid_raises(monkeypatch, value):
    # A set-but-unrecognized value fails loud, like _effective_anthropic_cache_ttl.
    with pytest.raises(ValueError, match="ANTHROPIC_PRIOR_TURN_CACHE"):
        configure_process_settings(monkeypatch, ANTHROPIC_PRIOR_TURN_CACHE=value)


# ---------------------------------------------------------------------------
# Min-turn gate parsing
# ---------------------------------------------------------------------------


def test_prior_turn_cache_min_turns_default_when_unset(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    assert _prior_turn_cache_min_turns() == 4


@pytest.mark.parametrize(("raw", "expected"), [("1", 1), ("2", 2), ("  6  ", 6), ("10", 10)])
def test_prior_turn_cache_min_turns_parses_env(monkeypatch, raw, expected):
    configure_process_settings(monkeypatch, ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS=raw)
    assert _prior_turn_cache_min_turns() == expected


@pytest.mark.parametrize("raw", ["abc", "1.5"])
def test_prior_turn_cache_min_turns_malformed_fails_loud(monkeypatch, raw):
    with pytest.raises(ValueError, match="ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS"):
        configure_process_settings(monkeypatch, ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS=raw)


@pytest.mark.parametrize("raw", ["0", "-1"])
def test_prior_turn_cache_min_turns_below_one_fails_loud(monkeypatch, raw):
    with pytest.raises(ValueError, match="ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS"):
        configure_process_settings(monkeypatch, ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS=raw)


# ---------------------------------------------------------------------------
# Role / counting helpers
# ---------------------------------------------------------------------------


def test_is_user_role_matches_string_and_enum():
    class _R:
        @property
        def value(self):
            return "user"

    assert _is_message_user_role({"role": "user", "content": "hi"}) is True
    assert _is_message_user_role({"role": _R(), "content": "hi"}) is True


def test_is_user_role_false_for_other_roles_and_responses_items():
    assert _is_message_user_role({"role": "assistant", "content": "hi"}) is False
    assert _is_message_user_role({"role": "system", "content": "hi"}) is False
    assert _is_message_user_role({"role": "tool", "tool_call_id": "t", "content": "r"}) is False
    assert _is_message_user_role({"type": "function_call", "call_id": "c", "name": "n"}) is False
    assert _is_message_user_role({"type": "function_call_output", "call_id": "c", "output": "o"}) is False


def test_count_user_turns_counts_only_user_role():
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"type": "function_call", "call_id": "t1"},
        {"role": "tool", "tool_call_id": "t1", "content": "r"},
        {"role": "user", "content": "u2"},
    ]
    assert _count_user_turns(messages) == 2


def test_count_blocks_semantics():
    assert _count_message_content_blocks({"role": "assistant", "content": "hi"}) == 1
    assert _count_message_content_blocks({"role": "assistant", "content": "   "}) == 0
    assert _count_message_content_blocks({"role": "user", "content": [{"type": "text"}, {"type": "image"}]}) == 2
    assert _count_message_content_blocks({"role": "assistant", "content": "x", "tool_calls": [{"id": "a"}]}) == 2
    assert _count_message_content_blocks({"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}]}) == 2
    assert _count_message_content_blocks({"role": "tool", "tool_call_id": "t", "content": "r"}) == 1
    assert _count_message_content_blocks({"type": "function_call", "call_id": "c", "name": "n"}) == 1
    assert _count_message_content_blocks({"type": "function_call_output", "call_id": "c", "output": "o"}) == 1


def test_count_blocks_includes_provider_visible_thinking_blocks():
    assert (
        _count_message_content_blocks(
            {
                "role": "assistant",
                "content": "answer",
                "thinking_blocks": [
                    {"type": "thinking", "thinking": "step 1", "signature": "sig-1"},
                    {"type": "thinking", "thinking": "step 2", "signature": "sig-2"},
                ],
            }
        )
        == 3
    )


def test_content_already_cache_marked():
    assert (
        _content_already_cache_marked([{"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}]) is True
    )
    assert _content_already_cache_marked([{"type": "text", "text": "x"}]) is False
    assert _content_already_cache_marked("x") is False
    assert _content_already_cache_marked(None) is False
    assert _content_already_cache_marked([{"type": "image", "image_url": "x"}]) is False


# ---------------------------------------------------------------------------
# (e) Gating — non-Anthropic, flag off, below min-turns, short conversation.
# ---------------------------------------------------------------------------


def test_noop_for_non_anthropic(_enable_prior_turn):
    messages: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u1"}]
    messages += [{"role": "assistant", "content": f"a{i}"} for i in range(1, 25)]
    messages += [{"role": "user", "content": "active"}]
    assert (
        _apply_anthropic_history_cache(messages, "openai/gpt-5.4", ttls=resolve_anthropic_cache_ttls("openai/gpt-5.4"))
        is messages
    )


def test_noop_when_flag_off(monkeypatch):
    configure_process_settings(monkeypatch, ANTHROPIC_PRIOR_TURN_CACHE="0")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]
    assert _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL)) is messages


def test_noop_below_min_turns(monkeypatch):
    """Default threshold (4): a 2-user-turn chat must NOT get the sliding
    prior-turn write — that write would never be reused.
    """
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},  # only 2 user turns
    ]
    assert _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL)) is messages


@pytest.mark.parametrize("user_turns", [1, 2])
def test_gated_request_caches_the_split_system_session_tail(monkeypatch, user_turns):
    """With no history breakpoint the spare slot caches the system session tail.

    A first request and a short chat under the min-turn gate place no history
    breakpoint. The per-conversation tail of the split system prompt then sits
    after the last static breakpoint, and without its own marker it is billed
    as uncached input on every request until the gate opens.
    """
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    ttls = resolve_anthropic_cache_ttls(MODEL)
    system = {
        "role": "system",
        "content": "agent-static\n\ntenant catalog\n\nper-user session tail",
        SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY: (len("agent-static"), len("agent-static\n\ntenant catalog")),
    }
    history: list[dict[str, Any]] = []
    for turn in range(1, user_turns):
        history += [{"role": "user", "content": f"u{turn}"}, {"role": "assistant", "content": f"a{turn}"}]
    messages = _apply_anthropic_prompt_cache(
        [system, *history, {"role": "user", "content": "active"}], MODEL, ttls=ttls
    )

    result = _apply_anthropic_history_cache(messages, MODEL, ttls=ttls)

    assert [part["text"] for part in result[0]["content"]] == [
        "agent-static",
        "\n\ntenant catalog",
        "\n\nper-user session tail",
    ]
    assert [part.get("cache_control") for part in result[0]["content"]] == [{"type": "ephemeral"}] * 3
    assert _marked_indices(result) == [0]
    cached_tools = _apply_anthropic_tool_cache([{"type": "function", "function": {"name": "search"}}], MODEL, ttls=ttls)
    assert _total_cache_marker_count(result) + sum(1 for tool in cached_tools if "cache_control" in tool) == 4


def test_first_turn_tool_loop_bypasses_min_turn_gate(monkeypatch):
    """A tool loop reuses the prefix on the next iteration of the same user
    turn, so it should write the history breakpoint even below the default
    four-user-turn threshold.
    """
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "research this"},
        {"role": "assistant", "tool_calls": [{"id": "t1", "function": {"name": "search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "large search result"},
    ]

    result = _chain(messages)

    assert result is not messages
    assert _marked_indices(result) == [0, 3]
    assert result[3]["content"][0]["text"] == "large search result"
    assert result[3]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_turn_after_a_tool_loop_bypasses_min_turn_gate(monkeypatch):
    """The previous turn's tool loop just cached its history, so the next
    turn's opening request reads it back through a prior-turn breakpoint on
    that turn's answer instead of re-billing it as uncached input.
    """
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "research this"},
        {"role": "assistant", "tool_calls": [{"id": "t1", "function": {"name": "search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "large search result"},
        {"role": "assistant", "content": "Here is what I found."},
        {"role": "user", "content": "thanks, summarize it"},
    ]

    result = _chain(messages)

    assert _marked_indices(result) == [0, 4]
    assert result[4]["content"][0]["text"] == "Here is what I found."


def test_turn_after_a_plain_turn_still_obeys_min_turn_gate(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "research this"},
        {"role": "assistant", "tool_calls": [{"id": "t1", "function": {"name": "search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "large search result"},
        {"role": "assistant", "content": "Here is what I found."},
        {"role": "user", "content": "thanks"},
        {"role": "assistant", "content": "You're welcome."},
        {"role": "user", "content": "one more question"},
    ]

    result = _chain(messages)

    assert _marked_indices(result) == [0]


def test_tool_loop_ignores_trailing_active_runtime_context_suffixes(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "research this"},
        {"role": "assistant", "tool_calls": [{"id": "t1", "function": {"name": "search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "large search result"},
        {"role": "system", "content": "request-scoped runtime context", ACTIVE_TURN_RUNTIME_CONTEXT_KEY: True},
        {"role": "system", "content": "refreshed runtime context", ACTIVE_TURN_RUNTIME_CONTEXT_KEY: True},
    ]

    result = _chain(messages)

    assert result is not messages
    assert _marked_indices(result) == [0, 3]
    assert result[3]["content"][0]["text"] == "large search result"
    assert result[4] is messages[4]
    assert result[5] is messages[5]


@pytest.mark.parametrize("model", [MODEL, "openrouter/anthropic/claude-sonnet-4.6"])
def test_provider_boundary_preserves_trailing_runtime_context(_enable_prior_turn, model):
    messages = [
        {"role": "system", "content": "stable instructions"},
        {"role": "user", "content": "research this"},
        {"role": "system", "content": "<datetime>now</datetime>", ACTIVE_TURN_RUNTIME_CONTEXT_KEY: True},
    ]

    _validate_anthropic_ordered_system_messages(messages, model)

    assert [message["role"] for message in messages] == ["system", "user", "system"]
    assert ACTIVE_TURN_RUNTIME_CONTEXT_KEY in messages[-1]


def test_provider_boundary_rejects_unmarked_trailing_system_notice(_enable_prior_turn):
    messages = [
        {"role": "system", "content": "stable instructions"},
        {"role": "user", "content": "research this"},
        {"role": "system", "content": "guardrail feedback"},
    ]

    with pytest.raises(ValueError, match="ordered mid-history system/developer"):
        _validate_anthropic_ordered_system_messages(messages, MODEL)


@pytest.mark.parametrize("model", [MODEL, "openrouter/anthropic/claude-sonnet-4.6"])
@pytest.mark.parametrize("role", ["system", "developer"])
def test_provider_boundary_rejects_ordered_mid_history_system_notice(_enable_prior_turn, role, model):
    messages = [
        {"role": "system", "content": "stable instructions"},
        {"role": "user", "content": "first"},
        {"role": role, "content": "Please correct the draft."},
        {"role": "user", "content": "active"},
    ]

    with pytest.raises(ValueError, match="ordered mid-history system/developer"):
        _validate_anthropic_ordered_system_messages(messages, model)
    assert [message["role"] for message in messages] == ["system", "user", role, "user"]


def test_provider_boundary_applies_to_bedrock_claude_without_prompt_caching():
    """Losing a block's position is an adapter property, not a caching one.

    Bedrock's Converse adapter hoists system messages whether or not AWS has
    enabled prompt caching for the model, so the ordering guard cannot be gated
    on ``_supports_anthropic_prompt_cache``.
    """
    uncached_bedrock_model = "bedrock/anthropic.claude-unlisted-v1:0"
    assert get_model_spec(uncached_bedrock_model) is None
    messages = [
        {"role": "system", "content": "stable instructions"},
        {"role": "user", "content": "first"},
        {"role": "system", "content": "Please correct the draft."},
        {"role": "user", "content": "active"},
    ]

    with pytest.raises(ValueError, match="ordered mid-history system/developer"):
        _validate_anthropic_ordered_system_messages(messages, uncached_bedrock_model)


def test_incomplete_first_turn_tool_request_still_obeys_min_turn_gate(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "research this"},
        {"role": "assistant", "tool_calls": [{"id": "t1", "function": {"name": "search", "arguments": "{}"}}]},
    ]

    result = _chain(messages)

    assert _marked_indices(result) == [0]


def test_prior_turn_cache_ignores_trailing_active_runtime_context_suffix(_enable_prior_turn):
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "system", "content": "request-scoped runtime context", ACTIVE_TURN_RUNTIME_CONTEXT_KEY: True},
    ]

    result = _chain(messages)

    assert _marked_indices(result) == [0, 2]
    assert result[2]["content"][0]["text"] == "a1"
    assert result[4] is messages[4]


def test_tool_loop_marks_latest_completed_tool_result(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "research this"},
        {"role": "assistant", "tool_calls": [{"id": "t1", "function": {"name": "search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "first result"},
        {"role": "assistant", "tool_calls": [{"id": "t2", "function": {"name": "fetch", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t2", "content": "second result"},
    ]

    result = _chain(messages)

    assert _marked_indices(result) == [0, 5]
    assert result[5]["content"][0]["text"] == "second result"
    assert result[5]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert result[3] is messages[3]


def test_tool_loop_with_trailing_incomplete_request_obeys_min_turn_gate(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "research this"},
        {"role": "assistant", "tool_calls": [{"id": "t1", "function": {"name": "search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "first result"},
        {"role": "assistant", "tool_calls": [{"id": "t2", "function": {"name": "fetch", "arguments": "{}"}}]},
    ]

    result = _chain(messages)

    assert _marked_indices(result) == [0]


def test_tool_loop_bypass_requires_completed_tool_result_at_tail(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "research this"},
        {"role": "assistant", "tool_calls": [{"id": "t1", "function": {"name": "search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "first result"},
        {"role": "assistant", "content": "done"},
    ]

    result = _chain(messages)

    assert _marked_indices(result) == [0]


def test_tool_loop_with_already_marked_tool_result_reuses_anchor(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": "research this"},
        {"role": "assistant", "tool_calls": [{"id": "t1", "function": {"name": "search", "arguments": "{}"}}]},
        {
            "role": "tool",
            "tool_call_id": "t1",
            "content": [{"type": "text", "text": "first result", "cache_control": {"type": "ephemeral"}}],
        },
    ]

    result = _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL))

    assert result is messages
    assert _marked_indices(result) == [0, 3]


def test_tool_loop_with_already_marked_tool_result_can_place_intermediate(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": "research this"},
    ]
    messages += [{"role": "assistant", "content": f"a{i}"} for i in range(1, 25)]
    messages += [
        {"role": "assistant", "tool_calls": [{"id": "t1", "function": {"name": "search", "arguments": "{}"}}]},
        {
            "role": "tool",
            "tool_call_id": "t1",
            "content": [{"type": "text", "text": "first result", "cache_control": {"type": "ephemeral"}}],
        },
    ]

    result = _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL))

    marked = _marked_indices(result)
    assert len(marked) == 3
    assert marked[0] == 0
    assert marked[-1] == len(messages) - 1
    assert 18 <= _block_distance(result, marked[1], marked[-1]) <= 20


def test_tool_use_part_id_takes_precedence_over_call_id(monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "research this"},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "preferred-id",
                    "call_id": "ignored-call-id",
                    "name": "search",
                    "input": {},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "preferred-id", "content": "result"},
    ]

    result = _chain(messages)

    assert _marked_indices(result) == [0, 3]


def test_noop_for_short_conversation(_enable_prior_turn):
    """< 3 messages → no prior turn to cache."""
    assert _apply_anthropic_history_cache([], MODEL, ttls=resolve_anthropic_cache_ttls(MODEL)) == []
    two = [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]
    assert _apply_anthropic_history_cache(two, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL)) is two


def test_noop_when_all_messages_are_user(_enable_prior_turn):
    messages = [
        {"role": "user", "content": "u1"},
        {"role": "user", "content": "u2"},
        {"role": "user", "content": "u3"},
    ]
    assert _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL)) is messages


def test_applies_at_default_min_turn_threshold(monkeypatch):
    """Once the conversation reaches the default threshold (4 user turns) the
    prior-turn breakpoint is placed on the last non-user message.
    """
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
        {"role": "assistant", "content": "a3"},
        {"role": "user", "content": "u4"},  # 4 user turns
    ]
    result = _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL))
    assert result is not messages
    assert result[6]["content"][0]["text"] == "a3"
    assert result[6]["content"][0]["cache_control"] == {"type": "ephemeral"}


# ---------------------------------------------------------------------------
# (g) Prior-turn-only placement is byte-identical to the pre-rework behavior
# for a history with <= 20 stable blocks (no intermediate placed).
# ---------------------------------------------------------------------------


def test_prior_turn_only_placement_is_byte_identical(_enable_prior_turn):
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},  # active turn
    ]
    expected = [
        {"role": "system", "content": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": [{"type": "text", "text": "a1", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": "u2"},
    ]
    assert _chain(messages) == expected


def test_prior_turn_marks_for_bedrock_claude(_enable_prior_turn):
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]
    result = _apply_anthropic_history_cache(
        messages,
        "bedrock/anthropic.claude-sonnet-5-5",
        ttls=resolve_anthropic_cache_ttls("bedrock/anthropic.claude-sonnet-5-5"),
    )
    assert result is not messages
    assert result[2]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_prior_turn_walks_past_tool_calls_only_message(_enable_prior_turn):
    """Assistant entries with only tool_calls and no text content are walked
    past so the prior-turn breakpoint lands on actual markable content.
    """
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "checking...", "tool_calls": [{"id": "t1"}]},
        {"role": "tool", "tool_call_id": "t1", "content": "result"},
        {"role": "assistant", "tool_calls": [{"id": "t2"}]},  # no text → skipped
        {"role": "user", "content": "next question"},  # active turn
    ]
    result = _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL))
    assert result[4] is messages[4]  # tool_calls-only assistant untouched
    assert result[3]["content"][0]["text"] == "result"
    assert result[3]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_prior_turn_skips_already_marked_system_no_op(_enable_prior_turn):
    """Regression for the #211 Bugbot finding: when the only non-user content
    between system and the active turn is unmarkable, the walk must NOT fall
    back onto the already-marked system message — it returns unchanged.
    """
    marked_system = [{"type": "text", "text": "stable system prompt", "cache_control": {"type": "ephemeral"}}]
    messages = [
        {"role": "system", "content": marked_system},
        {"role": "assistant", "tool_calls": [{"id": "t1"}]},  # no markable content
        {"role": "user", "content": "next question"},
    ]
    assert _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL)) is messages


def test_does_not_mutate_caller(_enable_prior_turn):
    messages: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u1"}]
    messages += [{"role": "assistant", "content": f"a{i}"} for i in range(1, 25)]
    messages += [{"role": "user", "content": "active"}]
    snapshot = [dict(m) for m in messages]
    _chain(messages)
    assert messages == snapshot
    for msg in messages:
        assert "cache_control" not in str(msg.get("content", ""))


# ---------------------------------------------------------------------------
# (a) Long history (> 20 markable blocks) → BOTH breakpoints, <= 20 apart,
# total <= 4, distinct positions.
# ---------------------------------------------------------------------------


def test_both_breakpoints_on_long_history(_enable_prior_turn):
    messages: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u1"}]
    messages += [{"role": "assistant", "content": f"a{i}"} for i in range(1, 25)]  # idx 2..25
    messages += [{"role": "user", "content": "active"}]  # idx 26

    result = _chain(messages)
    assert result is not _apply_anthropic_prompt_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL))
    marked = _marked_indices(result)
    assert len(marked) == 3  # system + intermediate + prior-turn
    assert len(marked) <= 4  # tools is the 4th breakpoint; never exceed Anthropic's limit
    front_idx, intermediate_idx, prior_idx = marked
    assert front_idx == 0
    assert front_idx < intermediate_idx < prior_idx  # distinct, ordered
    assert result[intermediate_idx]["role"] == "assistant"
    distance = _block_distance(result, intermediate_idx, prior_idx)
    assert 18 <= distance <= 20  # inside the lookback window, at the back of it


def test_thinking_blocks_keep_intermediate_breakpoint_inside_provider_lookback(_enable_prior_turn):
    messages: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u1"}]
    for i in range(1, 21):
        message: dict[str, Any] = {"role": "assistant", "content": f"a{i}"}
        if i == 10:
            message["thinking_blocks"] = [
                {"type": "thinking", "thinking": "step 1", "signature": "sig-1"},
                {"type": "thinking", "thinking": "step 2", "signature": "sig-2"},
                {"type": "thinking", "thinking": "step 3", "signature": "sig-3"},
            ]
        messages.append(message)
    messages.append({"role": "user", "content": "active"})

    result = _chain(messages)

    marked = _marked_indices(result)
    assert marked == [0, 6, len(messages) - 2]
    assert 18 <= _block_distance(result, marked[1], marked[2]) <= 20


def test_both_breakpoints_on_tool_heavy_history(_enable_prior_turn):
    """Realistic tool-heavy history (assistant text → tool_use → tool_result
    cycles) still places exactly one extra breakpoint within the window.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u1"}]
    for i in range(1, 9):  # 8 cycles
        messages.append({"role": "assistant", "content": f"thinking {i}", "tool_calls": [{"id": f"c{i}"}]})
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"result {i}"})
        messages.append({"role": "assistant", "content": f"answer {i}"})
    messages.append({"role": "user", "content": "active"})

    result = _chain(messages)
    marked = _marked_indices(result)
    assert len(marked) == 3
    assert len(marked) <= 4
    front_idx, intermediate_idx, prior_idx = marked
    assert front_idx < intermediate_idx < prior_idx
    assert result[intermediate_idx].get("role") != "user"
    assert 18 <= _block_distance(result, intermediate_idx, prior_idx) <= 20


# ---------------------------------------------------------------------------
# (b) Short history → only the prior-turn breakpoint, no intermediate.
# ---------------------------------------------------------------------------


def test_no_intermediate_on_short_history(_enable_prior_turn):
    """Stable history <= 20 blocks: the front breakpoints' own 20-block
    lookback already reaches the prior-turn breakpoint, so no intermediate.
    """
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
        {"role": "assistant", "content": "a3"},
        {"role": "user", "content": "active"},
    ]
    result = _chain(messages)
    assert _marked_indices(result) == [0, 6]  # system + prior-turn only


# ---------------------------------------------------------------------------
# (c) Dead-band — only markable candidate is > 20 blocks back → no intermediate
# placed, prior-turn still placed.
# ---------------------------------------------------------------------------


def test_dead_band_no_intermediate_when_only_candidate_beyond_window(_enable_prior_turn):
    """idx 4..11 are unmarkable (tool_calls-only); the nearest markable
    non-user candidate (idx 3) sits 22 blocks from the prior-turn breakpoint
    at idx 25 — beyond the 20-block window. The intermediate must NOT be
    placed there; the prior-turn breakpoint is still placed.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u1"}]
    for i in range(2, 26):  # idx 2..25, single-block each
        if 4 <= i <= 11:
            messages.append({"role": "assistant", "tool_calls": [{"id": f"t{i}"}]})
        else:
            messages.append({"role": "assistant", "content": f"a{i}"})
    messages.append({"role": "user", "content": "active"})  # idx 26

    result = _chain(messages)
    assert _marked_indices(result) == [0, 25]  # system + prior-turn; idx 3 NOT marked


# ---------------------------------------------------------------------------
# (d) Unmarkable run in the window → walk to the next markable, or no-op;
# never mark a user or the system message.
# ---------------------------------------------------------------------------


def test_walks_past_unmarkable_anchor_to_next_markable(_enable_prior_turn):
    """When the ~18-blocks-back position is unmarkable (assistant with only
    tool_calls), the back-walk continues to the next markable non-user message
    still inside the window.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u1"}]
    for i in range(2, 26):  # idx 2..25, single-block each
        if i == 7:
            messages.append({"role": "assistant", "tool_calls": [{"id": "t1"}]})  # unmarkable
        else:
            messages.append({"role": "assistant", "content": f"a{i}"})
    messages.append({"role": "user", "content": "active"})  # idx 26

    result = _chain(messages)
    marked = _marked_indices(result)
    assert len(marked) == 3
    front_idx, intermediate_idx, prior_idx = marked
    assert intermediate_idx != 7  # the unmarkable position was skipped
    assert result[intermediate_idx].get("role") != "user"
    assert front_idx < intermediate_idx < prior_idx
    assert _block_distance(result, intermediate_idx, prior_idx) <= 20


def test_never_marks_user_when_window_is_all_users(_enable_prior_turn):
    """If the whole window of the back-walk is user messages, place nothing
    rather than marking a user turn — only system + prior-turn remain.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "assistant", "content": "early"}]
    messages += [{"role": "user", "content": f"u{i}"} for i in range(1, 24)]  # idx 2..24
    messages.append({"role": "assistant", "content": "final"})  # idx 25 — prior-turn breakpoint
    messages.append({"role": "user", "content": "active"})  # idx 26

    result = _chain(messages)
    assert _marked_indices(result) == [0, 25]
    for idx in _marked_indices(result):
        assert result[idx].get("role") != "user"


# ---------------------------------------------------------------------------
# Sidecar-split system front (interaction with the #499 prompt-cache split).
# ---------------------------------------------------------------------------


def test_treats_sidecar_split_system_as_front_breakpoint(_enable_prior_turn):
    """`_apply_anthropic_prompt_cache` (sidecar split) emits a system message
    whose content is TWO text parts with `cache_control` on the first
    (agent-static) part only. `_apply_anthropic_history_cache` must recognize
    that split system message as the already-marked front breakpoint: skip it
    in the prior-turn walk, break the intermediate walk on it (never cross it,
    never re-mark it), and keep the total at <= 4.
    """
    split_system = {
        "role": "system",
        "content": [
            {"type": "text", "text": "agent-static prefix", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "per-user suffix"},  # outside the cached prefix
        ],
    }
    messages: list[dict[str, Any]] = [split_system]
    messages += [{"role": "assistant", "content": f"a{i}"} for i in range(1, 25)]  # idx 1..24
    messages += [{"role": "user", "content": "active"}]  # idx 25

    # Run the history pass directly on the already-(split-)marked input.
    result = _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL))

    marked = _marked_indices(result)
    assert len(marked) == 3  # split-system front + intermediate + prior-turn
    front_idx, intermediate_idx, prior_idx = marked
    assert front_idx == 0
    assert front_idx < intermediate_idx < prior_idx  # never crossed/re-marked the front
    # The split system message is untouched: same object, still exactly one
    # cache_control marker on the first part, none on the per-user suffix.
    assert result[0] is messages[0]
    sys_parts = result[0]["content"]
    assert [p.get("cache_control") for p in sys_parts] == [{"type": "ephemeral"}, None]
    assert _block_distance(result, intermediate_idx, prior_idx) <= 20


def test_two_system_breakpoints_trade_away_intermediate_history_anchor(_enable_prior_turn):
    split_system = {
        "role": "system",
        "content": [
            {"type": "text", "text": "agent-static", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "tenant catalog", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "per-user suffix"},
        ],
    }
    messages: list[dict[str, Any]] = [split_system]
    messages += [{"role": "assistant", "content": f"a{i}"} for i in range(1, 25)]
    messages += [{"role": "user", "content": "active"}]

    result = _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL))

    marked = _marked_indices(result)
    assert marked == [0, 24]
    assert _cache_marker_count(result[0]["content"]) == 2
    assert _cache_marker_count(result[24]["content"]) == 1
    assert _total_cache_marker_count(result) == 3

    cached_tools = _apply_anthropic_tool_cache(
        [{"type": "function", "function": {"name": "search"}}],
        MODEL,
        ttls=resolve_anthropic_cache_ttls(MODEL),
    )
    assert sum(1 for tool in cached_tools if "cache_control" in tool) == 1
    assert _total_cache_marker_count(result) + 1 <= 4


def test_pending_two_offset_system_sidecar_trades_away_intermediate_history_anchor(_enable_prior_turn):
    system_content = "agent-static\n\ntenant catalog\n\nper-user suffix"
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": system_content,
            SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY: (len("agent-static"), len("agent-static\n\ntenant catalog")),
        }
    ]
    messages += [{"role": "assistant", "content": f"a{i}"} for i in range(1, 25)]
    messages += [{"role": "user", "content": "active"}]

    result = _apply_anthropic_history_cache(messages, MODEL, ttls=resolve_anthropic_cache_ttls(MODEL))

    marked = _marked_indices(result)
    assert marked == [24]
    assert result[0] is messages[0]
    assert _cache_marker_count(result[24]["content"]) == 1
    assert _total_cache_marker_count(result) == 1


# ---------------------------------------------------------------------------
# (f) Idempotency / no double-marking within a single pass.
# ---------------------------------------------------------------------------


def test_single_pass_marks_each_position_once(_enable_prior_turn):
    """One pass marks distinct positions only: the system breakpoint keeps its
    single mark, and the prior-turn and intermediate positions are distinct —
    no message is marked twice and the total never exceeds 4.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u1"}]
    messages += [{"role": "assistant", "content": f"a{i}"} for i in range(1, 25)]
    messages += [{"role": "user", "content": "active"}]

    result = _chain(messages)
    marked = _marked_indices(result)
    assert len(marked) == len(set(marked)) == 3
    assert len(marked) <= 4
    # The system breakpoint carries exactly one cache_control marker.
    sys_marks = sum(1 for part in result[0]["content"] if isinstance(part, dict) and "cache_control" in part)
    assert sys_marks == 1
