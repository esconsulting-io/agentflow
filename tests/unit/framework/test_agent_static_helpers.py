"""Unit tests for module-level and static helpers in ``framework.agents.agent``.

These functions are pure and live outside the main ``Agent.chat`` / ``_do``
loop — they're testable without standing up a real agent instance. They
also encode real invariants (multimodal input flattening, sub-agent
history merging, interrupted-turn detection) that regressions in would
cause silent user-visible failures:

- ``_stringify_user_input_for_capabilities`` normalizes vision-turn
  content-part arrays so planning/retrieval/reflection tools keep
  receiving plain strings.
- ``_build_sub_agent_scoped_history`` merges consecutive agent parts so
  the sub-agent's LLM sees clean user/assistant alternation.
- ``_history_contains_interrupted_tool_turn`` gates response_id chain
  clearing — missing it would cause the Responses API to reject the
  next request with a "No tool output found" error.
"""

from types import SimpleNamespace

import pytest

from framework.agents.agent import (
    Agent,
    _extract_text_input,
    _reflection_attempt_metadata,
    _replace_text_input,
    _stringify_user_input_for_capabilities,
)
from framework.models.enums import MessageRole

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# _stringify_user_input_for_capabilities
# ---------------------------------------------------------------------------


def test_stringify_plain_string_passes_through():
    assert _stringify_user_input_for_capabilities("hello") == "hello"


def test_stringify_empty_string_passes_through():
    assert _stringify_user_input_for_capabilities("") == ""


def test_stringify_extracts_text_parts_from_content_list():
    parts = [
        {"type": "text", "text": "first paragraph"},
        {"type": "image_url", "image_url": {"url": "..."}},
        {"type": "text", "text": "second paragraph"},
    ]
    assert _stringify_user_input_for_capabilities(parts) == "first paragraph\n\nsecond paragraph"


def test_stringify_single_text_part():
    assert _stringify_user_input_for_capabilities([{"type": "text", "text": "only"}]) == "only"


def test_stringify_ignores_text_parts_with_non_string_text():
    # Defensive: malformed content (e.g., ``text`` is a dict) must not crash.
    parts = [
        {"type": "text", "text": "good"},
        {"type": "text", "text": {"nested": "bad"}},
        {"type": "text"},  # missing text key
    ]
    assert _stringify_user_input_for_capabilities(parts) == "good"


def test_stringify_ignores_empty_text_strings():
    parts = [{"type": "text", "text": ""}, {"type": "text", "text": "real"}]
    assert _stringify_user_input_for_capabilities(parts) == "real"


def test_stringify_image_only_list_falls_back_to_str():
    # No text parts — must not return empty string silently. The helper
    # falls through to ``str(user_input)`` which at least surfaces what
    # the caller passed, even if unhelpful.
    parts = [{"type": "image_url", "image_url": {"url": "https://x"}}]
    result = _stringify_user_input_for_capabilities(parts)
    assert "image_url" in result


def test_tool_call_deltas_use_index_for_interleaved_argument_fragments():
    agent = Agent.__new__(Agent)
    tool_calls_buffer: dict[str, dict] = {}

    agent._process_tool_call_deltas(
        [
            SimpleNamespace(index=0, id="call_a", function=SimpleNamespace(name="tool_a", arguments='{"a"')),
            SimpleNamespace(index=1, id="call_b", function=SimpleNamespace(name="tool_b", arguments='{"b"')),
        ],
        tool_calls_buffer,
    )
    agent._process_tool_call_deltas(
        [
            SimpleNamespace(index=1, id=None, function=SimpleNamespace(name=None, arguments=": 2}")),
            SimpleNamespace(index=0, id=None, function=SimpleNamespace(name=None, arguments=": 1}")),
        ],
        tool_calls_buffer,
    )

    by_id = {tool_call["id"]: tool_call for tool_call in tool_calls_buffer.values()}
    assert by_id["call_a"]["function"]["arguments"] == '{"a": 1}'
    assert by_id["call_b"]["function"]["arguments"] == '{"b": 2}'


def test_tool_call_deltas_do_not_guess_when_idless_fragments_are_ambiguous():
    agent = Agent.__new__(Agent)
    tool_calls_buffer: dict[str, dict] = {
        "index:0": {"id": "call_a", "type": "function", "function": {"name": "tool_a", "arguments": "{}"}},
        "index:1": {"id": "call_b", "type": "function", "function": {"name": "tool_b", "arguments": "{}"}},
    }

    agent._process_tool_call_deltas(
        [SimpleNamespace(index=None, id=None, function=SimpleNamespace(name=None, arguments="bad"))],
        tool_calls_buffer,
    )

    assert tool_calls_buffer["index:0"]["function"]["arguments"] == "{}"
    assert tool_calls_buffer["index:1"]["function"]["arguments"] == "{}"


def test_stringify_non_list_non_string_falls_back_to_str():
    # Some callers pass dicts or numbers — must not raise.
    assert _stringify_user_input_for_capabilities({"a": 1}) == "{'a': 1}"
    assert _stringify_user_input_for_capabilities(42) == "42"


def test_stringify_list_of_strings_falls_back_to_str():
    # ``list[str]`` is neither a content-part list nor a plain string —
    # the helper only knows how to extract from dicts with ``type=text``.
    assert _stringify_user_input_for_capabilities(["a", "b"]) == "['a', 'b']"


# ---------------------------------------------------------------------------
# _replace_text_input
# ---------------------------------------------------------------------------


def test_replace_text_input_replaces_plain_string():
    assert _replace_text_input("hello", "with context") == "with context"


def test_replace_text_input_preserves_non_text_parts_and_collapses_text():
    image = {"type": "image_url", "image_url": {"url": "https://example.com/image.png"}}
    custom = {"type": "input_audio", "audio": {"id": "aud_123"}}

    result = _replace_text_input(
        [
            {"type": "text", "text": "first"},
            image,
            {"type": "text", "text": "second"},
            custom,
            "legacy-part",
        ],
        "with context",
    )

    assert result == [
        {"type": "text", "text": "with context"},
        image,
        custom,
        "legacy-part",
    ]


def test_replace_text_input_inserts_text_when_parts_have_no_text():
    image = {"type": "image_url", "image_url": {"url": "https://example.com/image.png"}}

    assert _replace_text_input([image], "with context") == [
        {"type": "text", "text": "with context"},
        image,
    ]


# ---------------------------------------------------------------------------
# _extract_text_input
# ---------------------------------------------------------------------------


def test_extract_text_input_plain_string():
    assert _extract_text_input("hello world") == "hello world"


def test_extract_text_input_returns_first_text_part():
    image = {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}}
    parts = [
        image,
        {"type": "text", "text": "the message"},
        {"type": "text", "text": "ignored"},
    ]
    assert _extract_text_input(parts) == "the message"


def test_extract_text_input_no_text_part_returns_empty():
    image = {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}}
    assert _extract_text_input([image]) == ""


def test_extract_text_input_unexpected_shape_returns_empty():
    assert _extract_text_input(None) == ""
    assert _extract_text_input(42) == ""


def test_extract_text_input_preserves_endpoint_enrichment():
    # The execution endpoint may have already wrapped the user message with
    # `<entity>` / `<document>` tags via `build_llm_input_with_context_tags`
    # before the agent runs retrieval. The agent's retrieval enrichment uses
    # this helper to rebuild on top of that text — pin the expected shape so
    # a future refactor can't silently strip the upstream tags.
    enriched = (
        '<entity system="crm" type="account" id="acc-1">Acme Corp</entity>\n\n'
        '<document file_id="file-1">contract.pdf — terms here</document>\n\n'
        "What's the renewal date?"
    )
    parts = [{"type": "text", "text": enriched}]
    assert _extract_text_input(parts) == enriched


# ---------------------------------------------------------------------------
# Agent._build_sub_agent_scoped_history
# ---------------------------------------------------------------------------


def _part(part_type: str, content: str) -> SimpleNamespace:
    return SimpleNamespace(part_type=part_type, content=content)


def test_build_sub_agent_scoped_history_empty_input():
    assert Agent._build_sub_agent_scoped_history(None) == []
    assert Agent._build_sub_agent_scoped_history([]) == []


def test_build_sub_agent_scoped_history_basic_alternation():
    parts = [
        _part("user", "ask"),
        _part("agent_text", "response"),
    ]
    assert Agent._build_sub_agent_scoped_history(parts) == [
        {"role": "user", "content": "ask"},
        {"role": "assistant", "content": "response"},
    ]


def test_build_sub_agent_scoped_history_merges_consecutive_agent_parts():
    # Pre-tool text + post-tool text from the same invocation land as
    # separate agent parts — they must fuse into one assistant message
    # so the LLM sees clean user/assistant alternation.
    parts = [
        _part("user", "q"),
        _part("agent_text", "pre-tool"),
        _part("agent_text", "post-tool"),
    ]
    result = Agent._build_sub_agent_scoped_history(parts)
    assert result == [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "pre-tool\n\npost-tool"},
    ]


def test_build_sub_agent_scoped_history_skips_empty_content():
    # A persisted agent-part with empty content (e.g. tool_calls without
    # accompanying text) must not pollute the history with an empty
    # assistant message.
    parts = [
        _part("user", "q"),
        _part("agent_text", ""),
        _part("agent_text", "real response"),
    ]
    assert Agent._build_sub_agent_scoped_history(parts) == [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "real response"},
    ]


def test_build_sub_agent_scoped_history_ignores_other_part_types():
    # tool_request / sub_agent_request rows aren't meaningful to a
    # sub-agent's own LLM history — they must be filtered out.
    parts = [
        _part("user", "q"),
        _part("tool_request", "search meetings"),
        _part("tool_response", "meeting results"),
        _part("agent_text", "answer"),
    ]
    assert Agent._build_sub_agent_scoped_history(parts) == [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "answer"},
    ]


def test_build_sub_agent_scoped_history_agent_before_user_creates_assistant():
    # Edge case: a sub-agent may have emitted a proactive agent message
    # first. The helper still produces a valid assistant message.
    parts = [
        _part("agent_text", "greeting"),
        _part("user", "q"),
    ]
    assert Agent._build_sub_agent_scoped_history(parts) == [
        {"role": "assistant", "content": "greeting"},
        {"role": "user", "content": "q"},
    ]


# ---------------------------------------------------------------------------
# Agent._history_contains_interrupted_tool_turn
# ---------------------------------------------------------------------------


def test_history_interrupted_empty_list_is_false():
    assert Agent._history_contains_interrupted_tool_turn([]) is False


def test_history_interrupted_detects_orphaned_tool_calls_at_end():
    # Assistant emitted tool_calls but no tool messages followed before
    # the conversation ended. The next user turn must clear any chained
    # response_id so the provider doesn't reject the request.
    history = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
    ]
    assert Agent._history_contains_interrupted_tool_turn(history) is True


def test_history_interrupted_detects_user_turn_before_tool_response():
    # User somehow got another turn in before tool results arrived.
    history = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "user", "content": "actually cancel"},
    ]
    assert Agent._history_contains_interrupted_tool_turn(history) is True


def test_history_interrupted_false_when_tool_results_follow():
    history = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "done"},
        {"role": "assistant", "content": "all set"},
    ]
    assert Agent._history_contains_interrupted_tool_turn(history) is False


def test_history_interrupted_false_when_assistant_responds_without_tool_calls():
    # An assistant text-only turn after tool_calls resolves the pending state.
    history = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "done"},
        {"role": "assistant", "content": "finished"},
        {"role": "user", "content": "thanks"},
    ]
    assert Agent._history_contains_interrupted_tool_turn(history) is False


def test_history_interrupted_handles_enum_roles():
    # MessageRole is ``str, Enum`` so string comparisons work, but the
    # helper uses ``getattr(r, "value", ...)`` to cover both.
    history = [
        {"role": MessageRole.USER, "content": "do it"},
        {"role": MessageRole.ASSISTANT, "content": "", "tool_calls": [{"id": "c1"}]},
    ]
    assert Agent._history_contains_interrupted_tool_turn(history) is True


def test_history_interrupted_assistant_without_tool_calls_never_triggers():
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "more"},
    ]
    assert Agent._history_contains_interrupted_tool_turn(history) is False


def test_history_interrupted_ignores_intermediate_tool_messages():
    # Tool messages don't reset the awaiting_follow_up flag — they ARE the
    # expected follow-up. Only a subsequent assistant (without tool_calls)
    # or no further activity resolves it.
    history = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "partial"},
        # Still awaiting an assistant response after the tool — interrupted.
    ]
    assert Agent._history_contains_interrupted_tool_turn(history) is True


# ---------------------------------------------------------------------------
# _reflection_attempt_metadata
# ---------------------------------------------------------------------------


def test_reflection_attempt_metadata_strips_whitespace_critique():
    """A whitespace-only critique must collapse to empty string, not a
    truthy whitespace blob — otherwise the downstream
    ``REFINEMENT_PROMPT.format(critique=...)`` injection would feed the
    LLM a blank refinement instruction on the retry turn.
    """
    entry = _reflection_attempt_metadata(
        {"adequate": False, "critique": "   "},
        attempt=1,
        max_attempts=3,
    )
    assert entry["critique"] == ""
    # Truthiness check at refinement-event call sites must see a falsy
    # value so the refinement-prompt injection is skipped.
    assert not entry["critique"]


def test_reflection_attempt_metadata_strips_leading_trailing_whitespace():
    """A real critique with stray whitespace must be returned trimmed."""
    entry = _reflection_attempt_metadata(
        {"adequate": False, "critique": "  needs more detail.  "},
        attempt=1,
        max_attempts=3,
    )
    assert entry["critique"] == "needs more detail."


def test_reflection_attempt_metadata_handles_non_string_critique():
    """A non-string critique (LLM tool-output bug) must coerce to empty,
    not crash on ``.strip()``.
    """
    entry = _reflection_attempt_metadata(
        {"adequate": False, "critique": None},
        attempt=2,
        max_attempts=3,
    )
    assert entry["critique"] == ""

    entry_bool = _reflection_attempt_metadata(
        {"adequate": False, "critique": False},
        attempt=2,
        max_attempts=3,
    )
    assert entry_bool["critique"] == ""
