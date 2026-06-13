"""Unit tests for ``_apply_anthropic_prior_turn_cache`` and related helpers.

The prior-turn cache breakpoint adds a second ``cache_control`` marker on
the last stable non-user message so Anthropic caches the full conversation
history up to turn N-1, not just the system+tools prefix. Enabled by
default; set ``ANTHROPIC_PRIOR_TURN_CACHE=0`` to disable for workloads
where single-turn traffic dominates and the extra write cost outweighs
cache hits.

The breakpoint slides forward one turn per request (each new position is
a billed cache write), so it is additionally gated on a minimum
completed-user-turn count (``ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS``,
default 4). The marking-mechanics tests below pin that threshold to 1 via
``_enable_prior_turn`` so they exercise the walk-back logic in isolation;
the gating behavior has its own dedicated tests.
"""

from __future__ import annotations

import pytest

from framework.llm.litellm_service import (
    _apply_anthropic_prior_turn_cache,
    _apply_anthropic_prompt_cache,
    _content_already_cache_marked,
    _count_user_turns,
    _is_message_user_role,
    _prior_turn_cache_enabled,
    _prior_turn_cache_min_turns,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _short_ttl(monkeypatch):
    """Force short TTL for cache-control assertions so these tests stay
    deterministic even if the project-wide default flips. The prior-turn
    tests assert the marker shape (``{"type": "ephemeral"}``) — they don't
    care about TTL, so pinning 5m keeps the assertions stable.
    """
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "5m")
    yield


@pytest.fixture()
def _enable_prior_turn(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE", raising=False)
    # The walk-back / shallow-copy tests assert marking mechanics, not the
    # turn-count gate. Pin the threshold to 1 so a 2-turn fixture still
    # reaches the marking code; the gate has its own tests below.
    monkeypatch.setenv("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", "1")
    yield


@pytest.fixture()
def _disable_prior_turn(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_PRIOR_TURN_CACHE", "0")
    yield


# ---------------------------------------------------------------------------
# Feature flag parsing — prior-turn cache defaults to ON; explicit off-values
# turn it off.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["0", "false", "False", "FALSE", "no", "NO", "off", "  off  "])
def test_prior_turn_cache_disabled_by_off_values(monkeypatch, value):
    monkeypatch.setenv("ANTHROPIC_PRIOR_TURN_CACHE", value)
    assert _prior_turn_cache_enabled() is False


@pytest.mark.parametrize("value", ["", "1", "true", "yes", "on", "maybe"])
def test_prior_turn_cache_enabled_for_non_off_values(monkeypatch, value):
    monkeypatch.setenv("ANTHROPIC_PRIOR_TURN_CACHE", value)
    assert _prior_turn_cache_enabled() is True


def test_prior_turn_cache_enabled_when_env_unset(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE", raising=False)
    assert _prior_turn_cache_enabled() is True


# ---------------------------------------------------------------------------
# Min-turn gate — short chats must NOT place the sliding prior-turn write
# ---------------------------------------------------------------------------


def test_prior_turn_cache_min_turns_default_when_unset(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", raising=False)
    assert _prior_turn_cache_min_turns() == 4


@pytest.mark.parametrize(("raw", "expected"), [("1", 1), ("2", 2), ("  6  ", 6), ("10", 10)])
def test_prior_turn_cache_min_turns_parses_env(monkeypatch, raw, expected):
    monkeypatch.setenv("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", raw)
    assert _prior_turn_cache_min_turns() == expected


@pytest.mark.parametrize("raw", ["abc", "1.5", "", " "])
def test_prior_turn_cache_min_turns_malformed_fails_loud(monkeypatch, raw):
    monkeypatch.setenv("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", raw)
    if raw.strip() == "":
        # Empty/whitespace is "unset" → documented default, not an error.
        assert _prior_turn_cache_min_turns() == 4
    else:
        with pytest.raises(ValueError, match="ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS"):
            _prior_turn_cache_min_turns()


@pytest.mark.parametrize("raw", ["0", "-1"])
def test_prior_turn_cache_min_turns_below_one_fails_loud(monkeypatch, raw):
    monkeypatch.setenv("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", raw)
    with pytest.raises(ValueError, match=">= 1"):
        _prior_turn_cache_min_turns()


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


def test_prior_turn_cache_noop_below_min_turns(monkeypatch):
    """Default threshold (4): a 2-user-turn chat must NOT get the sliding
    prior-turn breakpoint — that write would never be reused and would
    just eat the 1.25x cache-write premium on top of the system prefix.
    """
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE", raising=False)
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", raising=False)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},  # active turn — only 2 user turns
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    assert result is messages


def test_prior_turn_cache_tool_continuation_respects_min_turn_gate(monkeypatch):
    """Tool continuations still respect the min-turn cost gate.

    A single user turn can produce many tool calls, but the sliding prior-turn
    breakpoint is still a cache write at a new position. Keep the documented
    minimum-turn protection unless operators explicitly tune the threshold.
    """
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE", raising=False)
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", raising=False)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "tool", "tool_call_id": "t1", "content": "tool result"},
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    assert result is messages


def test_prior_turn_cache_applies_at_min_turn_threshold(monkeypatch):
    """Once the conversation reaches the threshold (4 user turns by
    default) the breakpoint is placed on the last non-user message before
    the active turn.
    """
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE", raising=False)
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", raising=False)
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "5m")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
        {"role": "assistant", "content": "a3"},
        {"role": "user", "content": "u4"},  # active turn — 4 user turns
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    assert result is not messages
    cached = result[6]  # last assistant before the trailing user turn
    assert cached["content"][0]["text"] == "a3"
    assert cached["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_prior_turn_cache_threshold_is_tunable(monkeypatch):
    """Lowering ``ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS`` re-enables the
    breakpoint for shorter chats (workloads with long-lived sessions).
    """
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE", raising=False)
    monkeypatch.setenv("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", "2")
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "5m")
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},  # 2 user turns — meets lowered threshold
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    assert result is not messages
    assert result[2]["content"][0]["text"] == "a1"
    assert result[2]["content"][0]["cache_control"] == {"type": "ephemeral"}


# ---------------------------------------------------------------------------
# _is_message_user_role
# ---------------------------------------------------------------------------


def test_is_user_role_matches_string_role():
    assert _is_message_user_role({"role": "user", "content": "hi"}) is True


def test_is_user_role_matches_enum_role():
    class _R:
        @property
        def value(self):
            return "user"

    assert _is_message_user_role({"role": _R(), "content": "hi"}) is True


def test_is_user_role_false_for_other_roles():
    assert _is_message_user_role({"role": "assistant", "content": "hi"}) is False
    assert _is_message_user_role({"role": "system", "content": "hi"}) is False
    assert _is_message_user_role({"role": "developer", "content": "hi"}) is False
    assert _is_message_user_role({"role": "tool", "tool_call_id": "t", "content": "r"}) is False


def test_is_user_role_false_for_responses_function_call_items():
    """Responses-API function_call / function_call_output items have no role."""
    assert _is_message_user_role({"type": "function_call", "call_id": "c", "name": "n"}) is False
    assert _is_message_user_role({"type": "function_call_output", "call_id": "c", "output": "o"}) is False


# ---------------------------------------------------------------------------
# _apply_anthropic_prior_turn_cache — feature-flag behavior
# ---------------------------------------------------------------------------


def test_prior_turn_cache_noop_when_flag_off(_disable_prior_turn):
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    assert result is messages


def test_prior_turn_cache_noop_for_openai_even_when_flag_on(_enable_prior_turn):
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "openai/gpt-5.4")
    assert result is messages


def test_prior_turn_cache_marks_assistant_for_bedrock_claude(_enable_prior_turn):
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},  # active turn
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0")
    assert result is not messages
    assert result[2]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_prior_turn_cache_noop_for_uncacheable_bedrock_claude(_enable_prior_turn):
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0")
    assert result is messages


# ---------------------------------------------------------------------------
# _apply_anthropic_prior_turn_cache — prefix walking
# ---------------------------------------------------------------------------


def test_prior_turn_cache_marks_assistant_before_current_user(_enable_prior_turn):
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},  # active turn
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    assert result is not messages
    assert len(result) == 4

    # Untouched entries keep their original refs (shallow-copy invariant).
    assert result[0] is messages[0]
    assert result[1] is messages[1]
    assert result[3] is messages[3]

    # Assistant at index 2 is replaced with a new dict carrying cache_control.
    cached_assistant = result[2]
    assert cached_assistant is not messages[2]
    assert cached_assistant["role"] == "assistant"
    marked_content = cached_assistant["content"]
    assert isinstance(marked_content, list)
    assert marked_content[0]["text"] == "a1"
    assert marked_content[0]["cache_control"] == {"type": "ephemeral"}


def test_prior_turn_cache_noop_for_short_conversation(_enable_prior_turn):
    """< 3 messages → no prior turn to cache."""
    assert _apply_anthropic_prior_turn_cache([], "anthropic/claude-sonnet-4-5") == []
    assert _apply_anthropic_prior_turn_cache([{"role": "user", "content": "hi"}], "anthropic/claude-sonnet-4-5") == [
        {"role": "user", "content": "hi"}
    ]
    assert _apply_anthropic_prior_turn_cache(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}],
        "anthropic/claude-sonnet-4-5",
    ) == [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]


def test_prior_turn_cache_noop_when_all_messages_are_user(_enable_prior_turn):
    """Pathological input: nothing but user messages."""
    messages = [
        {"role": "user", "content": "u1"},
        {"role": "user", "content": "u2"},
        {"role": "user", "content": "u3"},
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5")
    assert result is messages


def test_prior_turn_cache_marks_trailing_assistant_when_no_active_user_tail(_enable_prior_turn):
    """Conversation ending on assistant can still cache the last stable turn."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5")
    assert result is not messages
    assert result[2] is not messages[2]
    assert result[2]["content"][0]["text"] == "a1"
    assert result[2]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_prior_turn_cache_walks_past_tool_calls_only_message(_enable_prior_turn):
    """Assistant entries with only tool_calls and no content should be
    walked past so the breakpoint lands on actual markable content.
    """
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "checking...", "tool_calls": [{"id": "t1"}]},
        # Ambiguous: the previous assistant is after this one, but the message above has content — fine.
        {"role": "tool", "tool_call_id": "t1", "content": "result"},
        # Another assistant with ONLY tool_calls, no text content
        {"role": "assistant", "tool_calls": [{"id": "t2"}]},
        {"role": "user", "content": "next question"},  # active turn
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5")
    # Walked past the tool_calls-only assistant at index 4 and landed on the
    # tool message at index 3.
    assert result[4] is messages[4]  # tool_calls-only assistant untouched
    cached_tool = result[3]
    assert cached_tool is not messages[3]
    assert cached_tool["role"] == "tool"
    assert cached_tool["content"][0]["text"] == "result"
    assert cached_tool["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_prior_turn_cache_handles_multiple_trailing_user_messages(_enable_prior_turn):
    """Defensive: if somehow there are multiple trailing user messages
    (e.g. retries, injected context), we still cache the prior turn.
    """
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "a0"},
        {"role": "user", "content": "u_retry_1"},
        {"role": "user", "content": "u_retry_2"},
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5")
    assert result[1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert result[1]["content"][0]["text"] == "a0"


def test_prior_turn_cache_handles_responses_shape_function_call_items(_enable_prior_turn):
    """Responses-API-shaped items (function_call / function_call_output with
    no role) should be walked past since they have no markable content block.
    """
    messages = [
        {"role": "developer", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "checking..."},
        {"type": "function_call", "call_id": "t1", "name": "tool", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "t1", "output": "result"},
        {"role": "user", "content": "u2"},  # active turn
    ]
    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5")
    # Walked past function_call and function_call_output (no `content`),
    # landed on the assistant text at index 2.
    assert result[2] is not messages[2]
    assert result[2]["content"][0]["text"] == "checking..."
    assert result[2]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert result[3] is messages[3]  # function_call untouched
    assert result[4] is messages[4]  # function_call_output untouched


# ---------------------------------------------------------------------------
# Interaction with _apply_anthropic_prompt_cache
# ---------------------------------------------------------------------------


def test_both_breakpoints_coexist(_enable_prior_turn):
    """Chaining the two helpers should produce a messages list with cache
    markers on BOTH the system message and the last pre-user non-user
    message — the two Anthropic cache breakpoints are independent.
    """
    messages = [
        {"role": "system", "content": "stable system prompt"},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "second question"},  # active turn
    ]
    after_system = _apply_anthropic_prompt_cache(messages, "anthropic/claude-sonnet-4-5")
    after_both = _apply_anthropic_prior_turn_cache(after_system, "anthropic/claude-sonnet-4-5")

    # System breakpoint is on index 0
    sys_content = after_both[0]["content"]
    assert isinstance(sys_content, list)
    assert sys_content[0]["cache_control"] == {"type": "ephemeral"}
    assert sys_content[0]["text"] == "stable system prompt"

    # Prior-turn breakpoint is on index 2 (last non-user before the trailing user)
    prior_content = after_both[2]["content"]
    assert isinstance(prior_content, list)
    assert prior_content[0]["cache_control"] == {"type": "ephemeral"}
    assert prior_content[0]["text"] == "first answer"

    # User messages untouched
    assert after_both[1] is messages[1]
    assert after_both[3] is messages[3]


def test_prior_turn_cache_preserves_original_messages_list(_enable_prior_turn):
    """Guarantee that the helper never mutates the caller's list or dicts."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]
    snapshot = [dict(m) for m in messages]
    _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5")
    assert messages == snapshot
    for msg in messages:
        assert "cache_control" not in str(msg.get("content", ""))


# ---------------------------------------------------------------------------
# _content_already_cache_marked helper
# ---------------------------------------------------------------------------


def test_content_already_cache_marked_detects_marked_text_part():
    content = [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]
    assert _content_already_cache_marked(content) is True


def test_content_already_cache_marked_returns_false_for_unmarked_text():
    content = [{"type": "text", "text": "sys"}]
    assert _content_already_cache_marked(content) is False


def test_content_already_cache_marked_returns_false_for_bare_string():
    assert _content_already_cache_marked("sys") is False


def test_content_already_cache_marked_returns_false_for_none():
    assert _content_already_cache_marked(None) is False


def test_content_already_cache_marked_returns_false_for_non_text_parts():
    content = [{"type": "image", "image_url": "x"}]
    assert _content_already_cache_marked(content) is False


# ---------------------------------------------------------------------------
# Re-marking guard — the "wasted breakpoint" bug
# ---------------------------------------------------------------------------


def test_prior_turn_cache_does_not_remark_already_cached_system(_enable_prior_turn):
    """Regression for the Bugbot finding on #211: when all non-user messages
    between the system and the trailing user turn lack markable content,
    the inner walk used to fall all the way back to the system message
    and "mark" it again — but the system was already tagged by
    ``_apply_anthropic_prompt_cache``, so the prior-turn breakpoint was
    wasted on the same position. The helper must now detect already-
    marked content and return the input unchanged instead.
    """
    # Start with the system already cache-marked (simulates the output of
    # ``_apply_anthropic_prompt_cache``).
    marked_system_content = [{"type": "text", "text": "stable system prompt", "cache_control": {"type": "ephemeral"}}]
    messages = [
        {"role": "system", "content": marked_system_content},
        # Assistant with ONLY tool_calls — no markable content.
        {"role": "assistant", "tool_calls": [{"id": "t1"}]},
        # Active user turn.
        {"role": "user", "content": "next question"},
    ]

    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5")

    # Must return unchanged — no redundant re-marking of the system message.
    assert result is messages


def test_prior_turn_cache_walks_past_already_marked_to_earlier_non_user(_enable_prior_turn):
    """When a later message is already marked but an earlier non-user
    position has unmarked markable content, the walk should skip the
    already-marked one and mark the earlier one.

    (This is a pathological case but verifies the walk logic is correct.)
    """
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "early answer"},
        {
            "role": "assistant",
            # Already marked.
            "content": [{"type": "text", "text": "cached reply", "cache_control": {"type": "ephemeral"}}],
        },
        {"role": "user", "content": "new question"},
    ]

    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5")

    # Index 2 is already marked → skip.
    assert result[2] is messages[2]
    # Index 1 is the earlier unmarked non-user assistant → mark it.
    assert result[1] is not messages[1]
    assert result[1]["content"][0]["text"] == "early answer"
    assert result[1]["content"][0]["cache_control"] == {"type": "ephemeral"}


# ---------------------------------------------------------------------------
# Skip mid-conversation users in the inner walk
# ---------------------------------------------------------------------------


def test_prior_turn_cache_skips_mid_conversation_user_in_inner_walk(_enable_prior_turn):
    """When walking back for markable content, mid-conversation user
    messages must be skipped (the docstring says "last non-user message").
    Without the skip, a user message could get the breakpoint instead of
    the assistant/tool that actually ends the prior turn.
    """
    messages = [
        {"role": "system", "content": "sys"},
        # Earlier turn: user → assistant with text
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        # Later turn: user → assistant with only tool_calls (no markable content)
        {"role": "user", "content": "second question"},
        {"role": "assistant", "tool_calls": [{"id": "t1"}]},
        {"role": "tool", "tool_call_id": "t1"},
        # Active turn
        {"role": "user", "content": "third question"},
    ]

    result = _apply_anthropic_prior_turn_cache(messages, "anthropic/claude-sonnet-4-5")

    # Active user (idx 6) untouched.
    assert result[6] is messages[6]
    # tool (idx 5) has no content so it's skipped.
    assert result[5] is messages[5]
    # assistant tool_calls-only (idx 4) has no text content → skipped.
    assert result[4] is messages[4]
    # idx 3 is a mid-conversation user — MUST be skipped now.
    assert result[3] is messages[3]
    # idx 2 is the earlier assistant with text → mark it.
    assert result[2] is not messages[2]
    assert result[2]["content"][0]["text"] == "first answer"
    assert result[2]["content"][0]["cache_control"] == {"type": "ephemeral"}
