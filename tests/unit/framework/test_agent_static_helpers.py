"""Unit tests for module-level and static helpers in ``framework.agents.agent``.

These functions are pure and live outside the main ``Agent.chat`` / ``_do``
loop — they're testable without standing up a real agent instance. They
encode real invariants (multimodal input flattening, interrupted-turn
detection) that regressions in would cause silent user-visible failures:

- ``_stringify_user_input_for_capabilities`` normalizes vision-turn
  content-part arrays so planning/retrieval/reflection tools keep
  receiving plain strings.
- ``history_contains_interrupted_tool_turn`` gates response_id chain
  clearing — missing it would cause the Responses API to reject the
  next request with a "No tool output found" error.

Sub-agent scoped-history rebuild lives in its own dedicated test file
(``test_sub_agent_scoped_history_rebuild.py``) since it now produces
proper LLM chat-history shape (tool_calls, tool messages, reasoning).
"""

from types import SimpleNamespace

import pytest

from framework.agents.agent import (
    Agent,
    _reflection_attempt_metadata,
    _stringify_user_input_for_capabilities,
)
from framework.agents.history_rebuilder import history_contains_interrupted_tool_turn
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


def test_tool_call_deltas_do_not_append_idless_fragment_to_single_open_call():
    agent = Agent.__new__(Agent)
    tool_calls_buffer: dict[str, dict] = {
        "index:0": {"id": "call_a", "type": "function", "function": {"name": "tool_a", "arguments": '{"a"'}}
    }

    agent._process_tool_call_deltas(
        [SimpleNamespace(index=None, id=None, function=SimpleNamespace(name="tool_b", arguments='{"b"'))],
        tool_calls_buffer,
    )

    assert tool_calls_buffer == {
        "index:0": {"id": "call_a", "type": "function", "function": {"name": "tool_a", "arguments": '{"a"'}}
    }


def test_stringify_non_list_non_string_falls_back_to_str():
    # Some callers pass dicts or numbers — must not raise.
    assert _stringify_user_input_for_capabilities({"a": 1}) == "{'a': 1}"
    assert _stringify_user_input_for_capabilities(42) == "42"


def test_stringify_list_of_strings_falls_back_to_str():
    # ``list[str]`` is neither a content-part list nor a plain string —
    # the helper only knows how to extract from dicts with ``type=text``.
    assert _stringify_user_input_for_capabilities(["a", "b"]) == "['a', 'b']"


# ---------------------------------------------------------------------------
# history_contains_interrupted_tool_turn
# ---------------------------------------------------------------------------


def test_history_interrupted_empty_list_is_false():
    assert history_contains_interrupted_tool_turn([]) is False


def test_history_interrupted_detects_orphaned_tool_calls_at_end():
    # Assistant emitted tool_calls but no tool messages followed before
    # the conversation ended. The next user turn must clear any chained
    # response_id so the provider doesn't reject the request.
    history = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
    ]
    assert history_contains_interrupted_tool_turn(history) is True


def test_history_interrupted_detects_user_turn_before_tool_response():
    # User somehow got another turn in before tool results arrived.
    history = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "user", "content": "actually cancel"},
    ]
    assert history_contains_interrupted_tool_turn(history) is True


def test_history_interrupted_false_when_tool_results_follow():
    history = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "done"},
        {"role": "assistant", "content": "all set"},
    ]
    assert history_contains_interrupted_tool_turn(history) is False


def test_history_interrupted_false_when_assistant_responds_without_tool_calls():
    # An assistant text-only turn after tool_calls resolves the pending state.
    history = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "done"},
        {"role": "assistant", "content": "finished"},
        {"role": "user", "content": "thanks"},
    ]
    assert history_contains_interrupted_tool_turn(history) is False


def test_history_interrupted_handles_enum_roles():
    # MessageRole is ``str, Enum`` so string comparisons work, but the
    # helper uses ``getattr(r, "value", ...)`` to cover both.
    history = [
        {"role": MessageRole.USER, "content": "do it"},
        {"role": MessageRole.ASSISTANT, "content": "", "tool_calls": [{"id": "c1"}]},
    ]
    assert history_contains_interrupted_tool_turn(history) is True


def test_history_interrupted_assistant_without_tool_calls_never_triggers():
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "more"},
    ]
    assert history_contains_interrupted_tool_turn(history) is False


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
    assert history_contains_interrupted_tool_turn(history) is True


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
