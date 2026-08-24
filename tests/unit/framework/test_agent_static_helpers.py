"""Unit tests for module-level and static helpers in ``framework.agents.agent``.

These functions are pure and live outside the main ``Agent.chat`` / ``_do``
loop — they're testable without standing up a real agent instance. They
encode real invariants (multimodal input flattening, interrupted-turn
detection) that regressions in would cause silent user-visible failures:

- ``extract_text_from_content`` normalizes vision-turn content-part arrays
  so the planning tool keeps receiving plain strings.
- ``history_contains_interrupted_tool_turn`` gates response_id chain
  clearing — missing it would cause the Responses API to reject the
  next request with a "No tool output found" error.

Sub-agent scoped-history rebuild lives in its own dedicated test file
(``test_sub_agent_scoped_history_rebuild.py``) since it now produces
proper LLM chat-history shape (tool_calls, tool messages, reasoning).
"""

from types import SimpleNamespace

import pytest

from framework.agents.agent import Agent, _active_turn_system_message
from framework.agents.history_rebuilder import history_contains_interrupted_tool_turn
from framework.agents.hydration_retention import INJECTED_CONTINUATION_KEY
from framework.llm._prompt_cache import _validate_anthropic_ordered_system_messages
from framework.models.enums import ACTIVE_TURN_RUNTIME_CONTEXT_KEY, MessageRole
from framework.vision.content_parts import extract_text_from_content

pytestmark = pytest.mark.unit


def test_active_turn_system_steering_is_allowed_after_current_user():
    """Temporary reflection/guardrail steering must satisfy Anthropic ordering."""
    steering = _active_turn_system_message("Please revise the answer.")
    messages = [
        {"role": MessageRole.SYSTEM, "content": "stable instructions"},
        {"role": MessageRole.USER, "content": "request"},
        steering,
    ]

    # The validator is called for effect: accepting the ordering means not raising.
    _validate_anthropic_ordered_system_messages(
        messages,
        "anthropic/claude-sonnet-4-5-20250929",
    )

    assert messages[-1] is steering
    assert steering[ACTIVE_TURN_RUNTIME_CONTEXT_KEY] is True


def test_active_turn_steering_survives_injected_user_continuation():
    """Marked steering stays valid once a mid-run continuation lands after it.

    The runtime appends user-role continuation messages (parent replies to
    sub-agents, root-agent artifact actions) while a turn is still running, so
    a marked steering message does not stay trailing. Requiring it to sit after
    the latest user message killed the turn on every Anthropic model.
    """
    steering = _active_turn_system_message("Turn budget warning: wrap up soon.")
    messages = [
        {"role": MessageRole.SYSTEM, "content": "stable instructions"},
        {"role": MessageRole.USER, "content": "do the long task"},
        {"role": MessageRole.ASSISTANT, "content": "working", "tool_calls": [{"id": "c1"}]},
        {"role": MessageRole.TOOL, "content": "result", "name": "lookup", "tool_call_id": "c1"},
        steering,
        {
            "role": MessageRole.USER,
            "content": "<system_events>plan row checked</system_events>",
            INJECTED_CONTINUATION_KEY: True,
        },
    ]

    # The validator is called for effect: accepting the ordering means not raising.
    _validate_anthropic_ordered_system_messages(
        messages,
        "anthropic/claude-sonnet-4-5-20250929",
    )

    assert messages[4] is steering


def test_unmarked_mid_history_system_message_still_raises():
    """The validator's actual protection: an unmarked mid-history system block."""
    messages = [
        {"role": MessageRole.SYSTEM, "content": "stable instructions"},
        {"role": MessageRole.USER, "content": "do the long task"},
        {"role": MessageRole.ASSISTANT, "content": "working", "tool_calls": [{"id": "c1"}]},
        {"role": MessageRole.TOOL, "content": "result", "name": "lookup", "tool_call_id": "c1"},
        {"role": MessageRole.SYSTEM, "content": "unmarked mid-history instructions"},
        {
            "role": MessageRole.USER,
            "content": "<system_events>plan row checked</system_events>",
            INJECTED_CONTINUATION_KEY: True,
        },
    ]

    with pytest.raises(ValueError, match="cannot preserve an ordered mid-history system/developer message"):
        _validate_anthropic_ordered_system_messages(messages, "anthropic/claude-sonnet-4-5-20250929")


# ---------------------------------------------------------------------------
# extract_text_from_content
# ---------------------------------------------------------------------------


def test_stringify_plain_string_passes_through():
    assert extract_text_from_content("hello") == "hello"


def test_stringify_empty_string_passes_through():
    assert extract_text_from_content("") == ""


def test_stringify_extracts_text_parts_from_content_list():
    parts = [
        {"type": "text", "text": "first paragraph"},
        {"type": "image_url", "image_url": {"url": "..."}},
        {"type": "text", "text": "second paragraph"},
    ]
    assert extract_text_from_content(parts) == "first paragraph\n\nsecond paragraph"


def test_stringify_single_text_part():
    assert extract_text_from_content([{"type": "text", "text": "only"}]) == "only"


def test_stringify_ignores_text_parts_with_non_string_text():
    # Defensive: malformed content (e.g., ``text`` is a dict) must not crash.
    parts = [
        {"type": "text", "text": "good"},
        {"type": "text", "text": {"nested": "bad"}},
        {"type": "text"},  # missing text key
    ]
    assert extract_text_from_content(parts) == "good"


def test_stringify_ignores_empty_text_strings():
    parts = [{"type": "text", "text": ""}, {"type": "text", "text": "real"}]
    assert extract_text_from_content(parts) == "real"


def test_image_only_list_yields_empty_without_leaking_media():
    # An image-only content list has no text parts, so it yields "" — the
    # image URL/base64 must never leak into the text portion.
    parts = [{"type": "image_url", "image_url": {"url": "https://x"}}]
    result = extract_text_from_content(parts)
    assert result == ""
    assert "image_url" not in result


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


def test_tool_call_deltas_do_not_double_build_repeated_function_name():
    # Some provider bridges resend the FULL function name on every delta while
    # streaming argument fragments. The name must be assigned, not appended, or
    # it double-builds (``search_web`` -> ``search_websearch_web`` -> "Unknown
    # tool"). Arguments still accumulate across fragments.
    agent = Agent.__new__(Agent)
    tool_calls_buffer: dict[str, dict] = {}

    agent._process_tool_call_deltas(
        [SimpleNamespace(index=0, id="call_a", function=SimpleNamespace(name="search_web", arguments='{"q"'))],
        tool_calls_buffer,
    )
    agent._process_tool_call_deltas(
        [SimpleNamespace(index=0, id=None, function=SimpleNamespace(name="search_web", arguments=': "x"}'))],
        tool_calls_buffer,
    )

    call = tool_calls_buffer["index:0"]
    assert call["function"]["name"] == "search_web"
    assert call["function"]["arguments"] == '{"q": "x"}'


def test_tool_call_deltas_set_name_once_when_streamed_only_on_opening_delta():
    # OpenAI delivers the name only on the opening delta and streams arguments
    # as fragments afterward; later fragments carry ``name=None``.
    agent = Agent.__new__(Agent)
    tool_calls_buffer: dict[str, dict] = {}

    agent._process_tool_call_deltas(
        [SimpleNamespace(index=0, id="call_a", function=SimpleNamespace(name="tool_a", arguments='{"a"'))],
        tool_calls_buffer,
    )
    agent._process_tool_call_deltas(
        [SimpleNamespace(index=0, id=None, function=SimpleNamespace(name=None, arguments=": 1}"))],
        tool_calls_buffer,
    )

    call = tool_calls_buffer["index:0"]
    assert call["function"]["name"] == "tool_a"
    assert call["function"]["arguments"] == '{"a": 1}'


class _CustomMetricsStub:
    """Minimal ``ExecutionContext`` stand-in for custom-metric recording."""

    def __init__(self):
        self._metrics: dict = {}

    def get_custom_metrics(self) -> dict:
        return self._metrics

    def add_custom_metric(self, key: str, value) -> None:
        self._metrics[key] = value


def test_forced_final_dropped_tool_calls_are_surfaced_not_silently_lost():
    # A provider that ignores ``tool_choice="none"`` on the wrap-up turn returns
    # tool calls that cannot be dispatched (budget exhausted). They must be
    # surfaced on the run's custom metrics, not silently discarded.
    context = _CustomMetricsStub()
    Agent._record_forced_final_dropped_tool_calls(
        context,
        [
            {"id": "call_a", "function": {"name": "search_web", "arguments": "{}"}},
            {"id": "call_b", "function": {"name": "fetch_records", "arguments": "{}"}},
        ],
    )
    assert context.get_custom_metrics()["forced_final_dropped_tool_calls"] == ["search_web", "fetch_records"]


def test_forced_final_dropped_tool_calls_accumulate_across_retries():
    context = _CustomMetricsStub()
    Agent._record_forced_final_dropped_tool_calls(
        context, [{"id": "call_a", "function": {"name": "search_web", "arguments": "{}"}}]
    )
    Agent._record_forced_final_dropped_tool_calls(
        context, [{"id": "call_b", "function": {"name": "fetch_records", "arguments": "{}"}}]
    )
    assert context.get_custom_metrics()["forced_final_dropped_tool_calls"] == ["search_web", "fetch_records"]


def test_stringify_non_list_non_string_falls_back_to_str():
    # Some callers pass dicts or numbers — must not raise.
    assert extract_text_from_content({"a": 1}) == "{'a': 1}"
    assert extract_text_from_content(42) == "42"


def test_list_of_bare_strings_joins_them():
    # A content list may carry bare-string parts; they are kept and joined,
    # matching the content-part flattening used elsewhere.
    assert extract_text_from_content(["a", "b"]) == "a\n\nb"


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
