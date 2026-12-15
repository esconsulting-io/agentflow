"""Offline prefix-stability attribution matrix for the outbound Anthropic request.

Anthropic builds its cache prefix as ``tools``, then ``system[]``, then
``messages[]``. The first block where consecutive requests differ is where every
downstream cached read is lost. The whole prompt-cache program rests on one
property: across every runtime mechanism that touches an outbound request, the
previous request must stay a byte-identical prefix of the next one -- except at
a small number of *documented* points where a mechanism deliberately rewrites
history, and there the rewrite must be bounded to one position and must be a
fixed point afterwards.

Every runtime mechanism that touches an outbound request gets a scenario here,
measured the same way: assemble consecutive
outbound requests through the real production paths (``_HistoryRebuilder`` /
``build_sub_agent_scoped_history`` / the real live-append message shapes /
``_inject_runtime_context_into_messages`` / ``replay_tool_result_evictions`` /
``ConversationMemoryManager`` / ``_apply_anthropic_prompt_cache`` /
``AnthropicConfig.transform_request``), digest the post-transform body
block-by-block with the shared ``digest_body`` / ``first_divergence`` helpers
in ``tests/utils/cache_attribution.py``, and assert the scenario's documented
divergence bound.

Scenario matrix and the bound each one asserts:

===  ===========================================  =====================================
 #   Scenario                                     Bound
===  ===========================================  =====================================
 1   Plain multi-turn chat                        strictly append-only
 2   Tool-loop turns (many requests per turn)     append-only within and across turns
 3   Sub-agent scoped (delegated) history         append-only
 4   Injected user-role continuations             injected bytes == rebuilt bytes;
                                                  append-only across turns; the live
                                                  injection keeps the user turn's
                                                  anchor and only appends
 5   Goal mode                                    strictly append-only; nothing on
                                                  the live turn or a trailing message
 6   Persisted turn input on every turn           strictly append-only as each
                                                  enriched turn ages
 7   Hydration eviction batch                     one ``changed`` block at the evicted
                                                  result; fixed point afterwards
 8   Compaction firing                            one ``changed`` block at the
                                                  compaction boundary; the compacted
                                                  shape is stable on the next request
 9   Cold-restart rebuild                         append-only; rebuild bytes == live
                                                  bytes
10   Mixed stress                                 every divergence attributable to
                                                  exactly one documented mechanism at
                                                  its bounded position; never in
                                                  ``tools``/``system[]``
11   Wall-clock sentinel                          no rendered byte comes from a clock
                                                  read anywhere in either rebuilder
===  ===========================================  =====================================

Every scenario is deterministic: user parts carry a fixed ``started_at`` (the
``<sent_at/>`` anchor derives from it, never from a clock read at assembly), the
summarizer is a stub, and there is no network and no database.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from typing import Any

from litellm.llms.anthropic.chat.transformation import AnthropicConfig
import pytest

from app.endpoints.chat_message_persistence import _build_persisted_turn_input
from app.endpoints.shared import BaseAgentRequest
from framework.agents._prompt_mixin import PromptMixin
from framework.agents._turn_budget_note import build_turn_budget_note
from framework.agents.conversation_memory import ConversationMemoryManager
from framework.agents.hydration_retention import replay_tool_result_evictions
from framework.agents.memory_checkpoint import SummaryRequest
from framework.agents.tool_executor import _with_replay_stable_arguments
from framework.context.message_roles import (
    INJECTED_CONTINUATION_KEY,
    USER_TURN_STARTED_AT_KEY,
    MessageRole,
    normalize_role,
)
from framework.context.turn_input import (
    TURN_INPUT_ENRICHMENT_KEY,
    build_turn_input_artifact,
    extract_turn_input_content,
)
from framework.conversations import history_rebuilder as history_rebuilder_module
from framework.conversations.history_rebuilder import (
    _HistoryRebuilder,
    build_sub_agent_scoped_history,
    stamp_user_message,
)
from framework.database.base import SYSTEM_EVENT_PART_TYPE, ConversationPartData
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.goals.transition_events import (
    GoalTransitionState,
    goal_state_digest,
    render_goal_state,
    render_goal_transition,
)
from framework.goals.turn_context import add_goal_prompt_blocks
from framework.llm._prompt_cache import (
    _apply_anthropic_history_cache,
    _apply_anthropic_prompt_cache,
    _strip_system_cache_breakpoint_offset,
    _validate_anthropic_ordered_system_messages,
    resolve_anthropic_cache_ttls,
)
from framework.llm.litellm_service import _strip_runtime_context_marker
from framework.llm.memory_config import MemoryConfig
from framework.llm.model_dispatch import _strip_internal_message_keys
from framework.model_requests.message_seq import SEQ_KEY, strip_seq_keys
from framework.models.system_events import SystemEventKind, build_system_event
from framework.models.turn_budget import TurnBudget
from framework.prompts.runtime_block_names import GOAL_MODE_PROMPT_BLOCK_NAME
from framework.prompts.runtime_blocks import (
    add_prompt_block_groups_to_request_context,
    build_user_turn_input_with_runtime_context,
    extract_persisted_runtime_user_context_blocks,
    route_prompt_blocks,
)
from framework.slack.agent_bridge import build_runtime_request
from framework.slack.events import normalize_slack_event
from framework.tools.result_serialization import tool_result_to_json_string
from tests.utils.cache_attribution import digest_body, first_divergence

pytestmark = pytest.mark.usefixtures("gpt_5_4_model_policy_for_tenant_a")


# ---------------------------------------------------------------------------
# Deterministic request-shaping constants
# ---------------------------------------------------------------------------

_CONVERSATION_ID = "conv_prefix_matrix"
_ROOT_CALL_ID = "root_call"
_SUB_CALL_ID = "sub_call"
# Bare id for the LiteLLM transform (the goal-mode test's model), prefixed id
# for the cache helpers, which resolve the provider from the prefix.
_MODEL = "claude-haiku-4-5-20251001"
_TARGET_MODEL = f"anthropic/{_MODEL}"
_TURN_ZERO = datetime(2026, 4, 20, 9, 0, 0)

_STATIC_SYSTEM_PROMPT = "\n".join(
    [
        "You are AgentFlow's root agent.",
        *[f"Static behavioral rule {index}: keep the answer grounded in the conversation." for index in range(200)],
    ]
)

_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": f"Deterministic stand-in for the {name} tool.",
            "parameters": {
                "type": "object",
                "properties": {"argument": {"type": "string"}},
                "required": ["argument"],
            },
        },
    }
    for name in ("lookup_record", "heavy_report", "create_artifact")
]


class _PromptHost(PromptMixin):
    """Minimal host that surfaces the real active-turn injector."""

    def __init__(self) -> None:
        self.name = "MainAgent"


def _request_context() -> RuntimeContext:
    """A plain direct-invocation context: no goal, no wiki, no reminders.

    Scenario 5 supplies goal mode's own context shape; everywhere else the
    injector must contribute nothing but the ``<sent_at/>`` stamp, so any
    divergence the matrix reports is attributable to the scenario's mechanism.
    """
    return RuntimeContext(memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT)


# ---------------------------------------------------------------------------
# In-memory conversation parts (no database)
# ---------------------------------------------------------------------------


def _user_part(
    *,
    seq: int,
    started_at: datetime,
    text: str,
    enriched_input: str | None = None,
    parent_call_id: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> ConversationPartData:
    enrichment: dict[str, Any] = {}
    if enriched_input is not None:
        enrichment[TURN_INPUT_ENRICHMENT_KEY] = build_turn_input_artifact(enriched_input)
    return ConversationPartData(
        id=f"user_{seq}",
        conversation_id=_CONVERSATION_ID,
        part_type="user",
        seq=seq,
        content=text,
        enrichment_data=enrichment,
        started_at=started_at,
        parent_call_id=parent_call_id,
        root_call_id=_ROOT_CALL_ID if parent_call_id else None,
        extra_metadata=extra_metadata or {},
    )


def _agent_part(
    *,
    seq: int,
    text: str,
    call_id: str = _ROOT_CALL_ID,
    parent_call_id: str | None = None,
    final: bool = False,
) -> ConversationPartData:
    return ConversationPartData(
        id=f"agent_{seq}",
        conversation_id=_CONVERSATION_ID,
        part_type="agent_text",
        seq=seq,
        content=text,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=_ROOT_CALL_ID if parent_call_id else None,
        extra_metadata={"final_response": True} if final else {},
    )


def _tool_request_part(
    *,
    seq: int,
    call_id: str,
    tool_name: str,
    args: dict[str, Any],
    parent_call_id: str = _ROOT_CALL_ID,
) -> ConversationPartData:
    return ConversationPartData(
        id=call_id,
        conversation_id=_CONVERSATION_ID,
        part_type="tool_request",
        seq=seq,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=parent_call_id,
        tool_name=tool_name,
        input_data=_jsonb_key_order(args),
        status="completed",
    )


def _jsonb_key_order(value: Any) -> Any:
    """The key order a persisted ``input_data`` / ``output_data`` comes back in:
    PostgreSQL JSONB stores object keys shortest-first, then bytewise, at every
    depth, not in insertion order."""
    if isinstance(value, dict):
        return {key: _jsonb_key_order(item) for key, item in sorted(value.items(), key=lambda kv: (len(kv[0]), kv[0]))}
    if isinstance(value, list):
        return [_jsonb_key_order(item) for item in value]
    return value


def _tool_response_part(
    *,
    seq: int,
    call_id: str,
    tool_name: str,
    output: dict[str, Any],
    parent_call_id: str = _ROOT_CALL_ID,
) -> ConversationPartData:
    return ConversationPartData(
        id=f"resp_{call_id}",
        conversation_id=_CONVERSATION_ID,
        part_type="tool_response",
        seq=seq,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=parent_call_id,
        tool_name=tool_name,
        output_data=_jsonb_key_order(output),
        status="completed",
    )


def _artifact_action_part(*, seq: int, started_at: datetime, body: str) -> ConversationPartData:
    """A root-scope ``artifact_action`` system event delivered as a continuation."""
    return ConversationPartData(
        id=f"artifact_action_{seq}",
        conversation_id=_CONVERSATION_ID,
        part_type=SYSTEM_EVENT_PART_TYPE,
        seq=seq,
        content=f"<system_events>\n{body}\n</system_events>",
        started_at=started_at,
        extra_metadata={"kind": "artifact_action", "show_in_timeline": True},
    )


# ---------------------------------------------------------------------------
# Shared assembly: parts -> messages -> wire body -> ordered block digest
# ---------------------------------------------------------------------------


def _rebuild(parts: list[ConversationPartData], *, parent_call_id: str | None = None) -> list[dict[str, Any]]:
    """Root-scope rebuild through the real rebuilder. Always cold: a fresh instance."""
    return _HistoryRebuilder(
        conversation_id=_CONVERSATION_ID,
        parent_call_id=parent_call_id,
        all_parts=list(parts),
    ).run()


def _live_user_message(text: str, sent_at: datetime, *, seq: int | None = None) -> dict[str, Any]:
    """The live turn's user message exactly as the agent appends it at turn start.

    ``USER_TURN_STARTED_AT_KEY`` carries the persisted send time; the injector
    renders the ``<sent_at/>`` anchor from it through the shared stamp helper,
    which is the same helper the rebuilder uses on the next request. That is
    what makes the live turn and its future replay byte-identical.
    """
    message: dict[str, Any] = {
        "role": MessageRole.USER,
        "content": text,
        USER_TURN_STARTED_AT_KEY: sent_at,
    }
    if seq is not None:
        message[SEQ_KEY] = seq
    return message


def _live_assistant_tool_call_message(
    *, call_id: str, tool_name: str, text: str, args: dict[str, Any]
) -> dict[str, Any]:
    """The assistant tool-call turn exactly as ``ToolExecutor`` appends it live.

    The arguments start as a provider streams them -- the model's own key
    order, compact separators, ASCII escapes -- and pass through the executor's
    real live-append rendering, which is what the next turn's rebuild of the
    persisted row has to reproduce byte for byte.
    """
    model_emitted = json.dumps(dict(reversed(list(args.items()))), separators=(",", ":"))
    tool_call = {
        "id": call_id,
        "type": "function",
        "function": {"name": tool_name, "arguments": model_emitted},
    }
    return {
        "role": MessageRole.ASSISTANT,
        "content": text,
        "tool_calls": [_with_replay_stable_arguments(tool_call, sub_agent_args_schema=None)],
    }


def _live_tool_result_message(*, call_id: str, tool_name: str, output: dict[str, Any]) -> dict[str, Any]:
    """The tool result exactly as ``ToolExecutor`` appends it live.

    Content is rendered by the real ``tool_result_to_json_string``, the same
    serializer the rebuilder routes persisted ``tool_response`` rows through.
    """
    return {
        "role": MessageRole.TOOL,
        "tool_call_id": call_id,
        "name": tool_name,
        "content": tool_result_to_json_string(output, tool_name=tool_name, tool_call_id=call_id),
    }


def _live_continuation_message(*, content: str, started_at: datetime, seq: int) -> dict[str, Any]:
    """A user-role continuation exactly as the agent injects it mid-turn.

    Both injection sites (a parent's reply to a sub-agent, and a root-scope
    artifact action) build this identical shape and stamp it through the shared
    helper, so the bytes match the rebuilder's replay of the same part.
    """
    message: dict[str, Any] = {
        "role": "user",
        "content": content,
        INJECTED_CONTINUATION_KEY: True,
        SEQ_KEY: seq,
    }
    stamp_user_message(message, started_at)
    return message


def _assemble(
    host: _PromptHost,
    history: list[dict[str, Any]],
    *,
    live: list[dict[str, Any]] | None = None,
    request_context: RuntimeContext | None = None,
) -> list[dict[str, Any]]:
    """Assemble one outbound request: static system prefix, history, live turn.

    Runs the real active-turn injector last, which is where the live user turn
    picks up its ``<sent_at/>`` anchor.
    """
    messages: list[dict[str, Any]] = [{"role": MessageRole.SYSTEM, "content": _STATIC_SYSTEM_PROMPT}]
    messages.extend(history)
    messages.extend(live or [])
    return host._inject_runtime_context_into_messages(
        messages=messages,
        request_context=request_context if request_context is not None else _request_context(),
    )


def _wire_body(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Push assembled messages through the real outbound tail, in production order.

    Mirrors ``LiteLLMService`` exactly: strip the internal seq sidecar, normalize
    roles, strip internal message keys, validate ordered system messages, place
    the static and sliding history cache breakpoints, strip the internal cache
    sidecars, then run LiteLLM's real Anthropic request transform.
    """
    normalized: list[dict[str, Any]] = []
    for message in strip_seq_keys(messages):
        wire = dict(message)
        wire["role"] = normalize_role(wire.get("role"))
        _strip_internal_message_keys(wire, keep_runtime_context_marker=True)
        normalized.append(wire)

    _validate_anthropic_ordered_system_messages(normalized, _TARGET_MODEL)
    tagged = _apply_anthropic_prompt_cache(normalized, _TARGET_MODEL, ttls=resolve_anthropic_cache_ttls(_TARGET_MODEL))
    tagged = _apply_anthropic_history_cache(tagged, _TARGET_MODEL, ttls=resolve_anthropic_cache_ttls(_TARGET_MODEL))
    tagged = _strip_system_cache_breakpoint_offset(tagged)
    tagged = _strip_runtime_context_marker(tagged)

    config = AnthropicConfig()
    optional_params = config.map_openai_params(
        non_default_params={"tools": _TOOLS, "max_tokens": 512},
        optional_params={},
        model=_MODEL,
        drop_params=False,
    )
    return config.transform_request(
        model=_MODEL,
        messages=tagged,
        optional_params=optional_params,
        litellm_params={},
        headers={},
    )


def _normalize_marker_wrapping(messages: list[Any]) -> list[Any]:
    """Render every ``tool_result`` in the one form a marker can be attached to.

    LiteLLM cannot hang a ``cache_control`` marker on a plain string, so marking
    a ``tool_result`` promotes its string content to a one-element text block.
    The text on the wire is identical -- only the wrapper the marker needed
    differs -- and the sliding history breakpoint moves forward by one turn on
    every request by design, so an unnormalized digest reports the breakpoint's
    own movement as a content divergence on every tool-using turn.

    ``digest_body`` already excludes the marker itself from the digest for
    exactly this reason: "a breakpoint marker is not prompt content, so moving
    one must not read as a content divergence." Normalizing the wrapper it
    forces is the same argument. Every ``tool_result`` is written in the wrapped
    form, marked or not, so the two sides compare on text alone.
    """

    def _walk(value: Any) -> Any:
        if isinstance(value, list):
            return [_walk(item) for item in value]
        if not isinstance(value, dict):
            return value
        normalized = {key: _walk(item) for key, item in value.items()}
        if normalized.get("type") == "tool_result" and isinstance(normalized.get("content"), str):
            normalized["content"] = [{"type": "text", "text": normalized["content"]}]
        return normalized

    return [_walk(message) for message in messages]


def _digest(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    body = _wire_body(messages)
    return digest_body({**body, "messages": _normalize_marker_wrapping(body.get("messages") or [])})


# ---------------------------------------------------------------------------
# Diagnostic divergence assertions
#
# A bound violation must tell a future engineer WHERE the prefix broke, not just
# that it broke: the attribution record (section / path / kind / index), the
# bound it violated, and the labels on both sides of the break.
# ---------------------------------------------------------------------------


def _first_message_index(digest: list[dict[str, Any]]) -> int:
    """Index of the first ``messages[]`` block: the end of the tools+system prefix."""
    for index, block in enumerate(digest):
        if block["section"] == "messages":
            return index
    raise AssertionError("digest has no messages[] block")


def _report(
    scenario: str,
    pair: str,
    previous: list[dict[str, Any]],
    current: list[dict[str, Any]],
    divergence: dict[str, Any],
    bound: str,
) -> str:
    index = divergence.get("index")
    window = []
    if isinstance(index, int):
        for offset in range(max(0, index - 1), min(len(current), index + 2)):
            window.append(
                {
                    "index": offset,
                    "previous": _block_summary(previous, offset),
                    "current": _block_summary(current, offset),
                }
            )
    return json.dumps(
        {
            "scenario": scenario,
            "pair": pair,
            "violated_bound": bound,
            "attribution": divergence,
            "previous_block_count": len(previous),
            "current_block_count": len(current),
            "blocks_around_divergence": window,
        },
        indent=2,
        default=str,
    )


def _block_summary(digest: list[dict[str, Any]], index: int) -> dict[str, Any] | None:
    if index >= len(digest):
        return None
    block = digest[index]
    return {
        "path": block["path"],
        "section": block["section"],
        "label": block["label"],
        "sha256": block["sha256"][:12],
        "char_len": block["char_len"],
    }


def _assert_append_only(scenario: str, digests: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Every consecutive pair only adds blocks after the previous request's last one."""
    assert len(digests) >= 2, f"{scenario}: need at least two consecutive requests"
    divergences: list[dict[str, Any]] = []
    for index in range(len(digests) - 1):
        previous, current = digests[index], digests[index + 1]
        divergence = first_divergence(previous, current)
        pair = f"request[{index}] -> request[{index + 1}]"
        assert divergence["kind"] == "appended", _report(
            scenario, pair, previous, current, divergence, "kind == 'appended'"
        )
        assert divergence["index"] is not None and divergence["index"] >= len(previous), _report(
            scenario, pair, previous, current, divergence, f"index >= len(previous) == {len(previous)}"
        )
        divergences.append(divergence)
    return divergences


def _assert_bounded_change(
    scenario: str,
    pair: str,
    previous: list[dict[str, Any]],
    current: list[dict[str, Any]],
    *,
    expected_index: int,
    mechanism: str,
) -> dict[str, Any]:
    """The mechanism rewrote exactly one block, at exactly the documented position.

    Everything before ``expected_index`` must still be byte-identical -- that is
    what keeps a compaction/eviction rewrite a bounded, one-time cost
    instead of a whole-conversation cache loss.
    """
    divergence = first_divergence(previous, current)
    assert divergence["kind"] == "changed", _report(
        scenario, pair, previous, current, divergence, f"kind == 'changed' ({mechanism})"
    )
    assert divergence["index"] == expected_index, _report(
        scenario, pair, previous, current, divergence, f"index == {expected_index} ({mechanism})"
    )
    assert [block["sha256"] for block in previous[:expected_index]] == [
        block["sha256"] for block in current[:expected_index]
    ], _report(scenario, pair, previous, current, divergence, f"prefix before {expected_index} byte-identical")
    assert divergence["section"] == "messages", _report(
        scenario, pair, previous, current, divergence, "section == 'messages'"
    )
    return divergence


def _assert_prefix_never_breaks_in_tools_or_system(scenario: str, digests: list[list[dict[str, Any]]]) -> None:
    """No mechanism may ever move a ``tools`` or ``system[]`` block.

    A break there costs the entire conversation's cached prefix, which is the
    exact defect the prompt-cache program shipped and then fixed.
    """
    for index in range(len(digests) - 1):
        previous, current = digests[index], digests[index + 1]
        divergence = first_divergence(previous, current)
        assert divergence["section"] in {"messages", None}, _report(
            scenario,
            f"request[{index}] -> request[{index + 1}]",
            previous,
            current,
            divergence,
            "divergence never in tools[] or system[]",
        )


# ---------------------------------------------------------------------------
# Scenario 1: plain multi-turn chat
# ---------------------------------------------------------------------------


def _plain_chat_requests(turns: int = 4) -> list[list[dict[str, Any]]]:
    host = _PromptHost()
    committed: list[ConversationPartData] = []
    requests: list[list[dict[str, Any]]] = []
    seq = 0
    for index in range(turns):
        sent_at = _TURN_ZERO + timedelta(days=index)
        user_text = f"Question {index}: what changed on account {index}?"
        requests.append(_assemble(host, _rebuild(committed), live=[_live_user_message(user_text, sent_at)]))
        seq += 1
        committed.append(_user_part(seq=seq, started_at=sent_at, text=user_text))
        seq += 1
        committed.append(_agent_part(seq=seq, text=f"Answer {index}: nothing material changed.", final=True))
    return requests


def test_scenario_1_plain_multi_turn_chat_is_strictly_append_only() -> None:
    """A plain user/assistant conversation never rewrites a byte it already sent.

    This is the floor the whole program stands on: with no goal, no tools, no
    eviction and no compaction, request N must be a byte-identical prefix of
    request N+1. Any volatility in the shared assembly path -- a clock read in
    the ``<sent_at/>`` stamp, a re-rendered system prefix, a non-deterministic
    rebuild -- breaks here first.
    """
    digests = [_digest(messages) for messages in _plain_chat_requests()]
    _assert_append_only("scenario_1_plain_chat", digests)
    _assert_prefix_never_breaks_in_tools_or_system("scenario_1_plain_chat", digests)


def test_scenario_1_user_anchors_derive_from_the_persisted_send_time() -> None:
    """The ``<sent_at/>`` anchor is the part's ``started_at``, never a clock read.

    Byte stability of every user turn depends on this: the anchor must be
    reproducible on every future rebuild of the same part. Asserting the exact
    rendered instant is what makes a wall-clock regression detectable offline
    (mutation gate M24).
    """
    requests = _plain_chat_requests()
    for index, messages in enumerate(requests):
        # History turns 0..index-1 plus the live turn: every user message must
        # carry the anchor for its own turn's pinned instant.
        user_messages = [message for message in messages if normalize_role(message.get("role")) == "user"]
        assert len(user_messages) == index + 1
        for turn, message in enumerate(user_messages):
            expected = (_TURN_ZERO + timedelta(days=turn)).replace(tzinfo=timezone.utc).isoformat()
            assert f'<sent_at utc="{expected}"/>' in str(message["content"]), (
                f"request[{index}] user turn {turn} lost its persisted send-time anchor: {message['content'][:200]!r}"
            )


# ---------------------------------------------------------------------------
# Scenario 2: tool-loop turns, multiple outbound requests per turn
# ---------------------------------------------------------------------------


def _tool_loop_requests() -> list[list[dict[str, Any]]]:
    """Three turns; each turn emits two outbound requests (pre-tool, post-tool)."""
    host = _PromptHost()
    committed: list[ConversationPartData] = []
    requests: list[list[dict[str, Any]]] = []
    seq = 0
    for index in range(3):
        sent_at = _TURN_ZERO + timedelta(days=index)
        user_text = f"Look up record {index}."
        call_id = f"call_{index}"
        args = {"argument": f"record-{index}", "limit": 5, "note": "café"}
        output = {"status": "ok", "record": {"title": "café", "id": index}}

        history = _rebuild(committed)
        live: list[dict[str, Any]] = [_live_user_message(user_text, sent_at)]
        # Request A: the model has not called a tool yet.
        requests.append(_assemble(host, history, live=list(live)))
        # Request B: the same turn, after the assistant's tool call and its result
        # were appended live by the executor.
        live.append(
            _live_assistant_tool_call_message(
                call_id=call_id, tool_name="lookup_record", text=f"Looking up record {index}.", args=args
            )
        )
        live.append(_live_tool_result_message(call_id=call_id, tool_name="lookup_record", output=output))
        requests.append(_assemble(host, history, live=list(live)))

        seq += 1
        committed.append(_user_part(seq=seq, started_at=sent_at, text=user_text))
        seq += 1
        committed.append(_agent_part(seq=seq, text=f"Looking up record {index}.", call_id=f"agent_call_{index}"))
        seq += 1
        committed.append(
            _tool_request_part(
                seq=seq,
                call_id=call_id,
                tool_name="lookup_record",
                args=args,
                parent_call_id=f"agent_call_{index}",
            )
        )
        seq += 1
        committed.append(
            _tool_response_part(
                seq=seq,
                call_id=call_id,
                tool_name="lookup_record",
                output=output,
                parent_call_id=f"agent_call_{index}",
            )
        )
        seq += 1
        committed.append(_agent_part(seq=seq, text=f"Record {index} is ok.", call_id=f"agent_call_{index}", final=True))
    return requests


def test_scenario_2_tool_loop_requests_are_append_only_within_and_across_turns() -> None:
    """A tool loop appends; it never rewrites the request it just sent.

    Two distinct failures live here. Within a turn, the executor appends the
    assistant tool-call message and the tool result to the live history, so the
    second request of the turn must extend the first. Across turns, the very
    same messages come back from persisted ``tool_request`` / ``tool_response``
    rows through the rebuilder -- if the rebuilt bytes differ from the bytes the
    executor sent live, every tool-using turn silently pays a full prefill.
    """
    digests = [_digest(messages) for messages in _tool_loop_requests()]
    _assert_append_only("scenario_2_tool_loop", digests)
    _assert_prefix_never_breaks_in_tools_or_system("scenario_2_tool_loop", digests)


def test_scenario_2_turn_budget_note_leaves_the_system_prefix_alone_outside_the_closing_requests() -> None:
    """A per-request note would rewrite the outbound request on every tool-loop iteration and lose its cache reads.

    One user turn runs a long tool loop under a budget whose limit matches the one the system prompt states. Only
    the closing requests carry the transient note; every other request sends a byte-identical ``system[]`` and
    extends the previous one, and no request moves the note into ``system[]``.
    """
    host = _PromptHost()
    budget = TurnBudget(base_max_turns=6)
    live: list[dict[str, Any]] = [_live_user_message("Check six records.", _TURN_ZERO)]
    bodies: list[dict[str, Any]] = []
    noted: list[bool] = []
    for turn in range(1, budget.effective_max_turns + 1):
        note = build_turn_budget_note(budget, turn=turn, tools_offered=True, stated_max_turns=6)
        noted.append(note is not None)
        bodies.append(_wire_body(_assemble(host, [], live=[*live, *([note] if note is not None else [])])))
        call_id = f"call_budget_{turn}"
        live.append(
            _live_assistant_tool_call_message(
                call_id=call_id, tool_name="lookup_record", text=f"Checking record {turn}.", args={"argument": turn}
            )
        )
        live.append(_live_tool_result_message(call_id=call_id, tool_name="lookup_record", output={"id": turn}))

    assert noted == [False, False, False, False, True, True]
    unnoted = [body for body, has_note in zip(bodies, noted, strict=True) if not has_note]
    assert all(body["system"] == unnoted[0]["system"] for body in unnoted)
    # The closing notes travel at the tail of ``messages[]``; the cached ``system[]`` prefix is untouched.
    assert all(body["system"] == unnoted[0]["system"] for body in bodies)
    assert all(
        ("Turn budget:" in json.dumps(body["messages"])) is has_note
        for body, has_note in zip(bodies, noted, strict=True)
    )
    unnoted_digests = [
        digest_body({**body, "messages": _normalize_marker_wrapping(body.get("messages") or [])}) for body in unnoted
    ]
    _assert_append_only("scenario_2_turn_budget_note", unnoted_digests)


# ---------------------------------------------------------------------------
# Scenario 3: sub-agent scoped (delegated) history
# ---------------------------------------------------------------------------


def _sub_agent_requests() -> list[list[dict[str, Any]]]:
    host = _PromptHost()
    committed: list[ConversationPartData] = []
    requests: list[list[dict[str, Any]]] = []
    seq = 0
    for index in range(3):
        sent_at = _TURN_ZERO + timedelta(days=index)
        query = f"Delegated question {index}."
        requests.append(
            _assemble(
                host,
                build_sub_agent_scoped_history(list(committed)),
                live=[_live_user_message(query, sent_at)],
            )
        )
        seq += 1
        committed.append(_user_part(seq=seq, started_at=sent_at, text=query, parent_call_id=_SUB_CALL_ID))
        seq += 1
        committed.append(
            _agent_part(
                seq=seq,
                text=f"Delegated answer {index}.",
                call_id=_SUB_CALL_ID,
                parent_call_id=_SUB_CALL_ID,
                final=True,
            )
        )
    return requests


def test_scenario_3_sub_agent_scoped_history_is_append_only() -> None:
    """Delegated turns cache like root turns; the scoped rebuilder is not a second renderer.

    ``build_sub_agent_scoped_history`` is a separate rebuild path from the root
    ``_HistoryRebuilder``. It stamps user turns through the same shared helper
    on purpose -- a second stamp implementation here would drift and break every
    delegated turn's prefix the moment it did.
    """
    digests = [_digest(messages) for messages in _sub_agent_requests()]
    _assert_append_only("scenario_3_sub_agent_scoped", digests)
    _assert_prefix_never_breaks_in_tools_or_system("scenario_3_sub_agent_scoped", digests)


# ---------------------------------------------------------------------------
# Scenario 4: injected user-role continuations
# ---------------------------------------------------------------------------


# Indices into ``_continuation_requests()``: the request before the continuation
# is injected, the same turn once it has been injected live, and the next turn,
# where the same part is replayed from the database instead.
_CONTINUATION_BEFORE = 0
_CONTINUATION_LIVE = 1
_CONTINUATION_REBUILT = 2


def _continuation_requests() -> list[list[dict[str, Any]]]:
    """Three turns; turn 0 takes a mid-turn artifact-action continuation.

    Request 1 sends the continuation as the agent injects it live. Request 2 and
    onwards replay the very same persisted part through the rebuilder. The two
    renderings must be byte-identical.
    """
    host = _PromptHost()
    committed: list[ConversationPartData] = []
    requests: list[list[dict[str, Any]]] = []
    seq = 0
    for index in range(3):
        sent_at = _TURN_ZERO + timedelta(days=index)
        user_text = f"Turn {index}: keep working the plan."
        history = _rebuild(committed)
        live: list[dict[str, Any]] = [_live_user_message(user_text, sent_at, seq=seq + 1)]
        action_part: ConversationPartData | None = None
        if index == 0:
            action_at = sent_at + timedelta(seconds=30)
            action_part = _artifact_action_part(
                seq=seq + 2,
                started_at=action_at,
                body="<artifact_action>plan row checked</artifact_action>",
            )
            requests.append(_assemble(host, history, live=list(live)))
            live.append(
                _live_continuation_message(content=action_part.content, started_at=action_at, seq=action_part.seq)
            )
        requests.append(_assemble(host, history, live=list(live)))

        seq += 1
        committed.append(_user_part(seq=seq, started_at=sent_at, text=user_text))
        if action_part is not None:
            seq += 1
            committed.append(action_part)
        seq += 1
        committed.append(_agent_part(seq=seq, text=f"Acknowledged {index}.", final=True))
    return requests


def _continuation_content(messages: list[dict[str, Any]]) -> str:
    contents = [str(m.get("content")) for m in messages if "<artifact_action>" in str(m.get("content"))]
    assert len(contents) == 1, f"expected exactly one continuation message, got {len(contents)}"
    return contents[0]


def test_scenario_4_injected_continuation_replays_byte_identically() -> None:
    """A mid-turn continuation must replay exactly as it was injected.

    Parent replies to sub-agents and root-scope artifact actions are appended as
    user-role messages while the turn is still running; on the next request the
    same conversation part comes back through the rebuilder instead. Two
    rendering sites for one part is precisely the shape that silently rewrites
    history, so the injected bytes and the rebuilt bytes must be identical --
    ``<sent_at/>`` anchor included, which is why both sites route through the
    one shared stamp helper.
    """
    requests = _continuation_requests()
    live_injected = _continuation_content(requests[_CONTINUATION_LIVE])
    rebuilt = _continuation_content(requests[_CONTINUATION_REBUILT])
    assert live_injected == rebuilt, json.dumps(
        {"live_injected": live_injected, "rebuilt": rebuilt}, indent=2, default=str
    )


def test_scenario_4_continuation_turns_are_append_only_across_turns() -> None:
    """Once the continuation is persisted, later turns only append.

    Compares the request before the continuation was injected with the next
    turn's request, where the continuation and the turn around it are all
    replayed from parts.
    """
    requests = _continuation_requests()
    digests = [
        _digest(requests[index]) for index in (_CONTINUATION_BEFORE, *range(_CONTINUATION_REBUILT, len(requests)))
    ]
    _assert_append_only("scenario_4_continuations", digests)
    _assert_prefix_never_breaks_in_tools_or_system("scenario_4_continuations", digests)


def test_scenario_4_live_injection_keeps_the_user_turn_anchor_and_only_appends() -> None:
    """A continuation injected mid-turn must not unanchor the live user turn.

    This matrix found the gap: ``_inject_runtime_context_into_messages`` used to
    render the ``<sent_at/>`` anchor onto the *latest* user message. A
    continuation lands after the live user turn, so that turn stopped being the
    latest and silently lost its anchor for the rest of the run -- the request's
    first message block was rewritten, then rewritten back on the next turn when
    the rebuilder stamped the persisted part. Two prefix breaks for a message
    whose content never changed.

    The injector now stamps the message carrying ``USER_TURN_STARTED_AT_KEY``,
    which is the run's own user turn regardless of what was appended after it,
    so injecting a continuation is purely additive: every block that existed
    before is byte-identical, and the divergence is an append.
    """
    requests = _continuation_requests()
    scenario = "scenario_4_live_injection"
    previous = _digest(requests[_CONTINUATION_BEFORE])
    current = _digest(requests[_CONTINUATION_LIVE])
    divergence = first_divergence(previous, current)

    assert divergence["kind"] in {"appended", "identical"}, _report(
        scenario, "before -> live continuation", previous, current, divergence, "purely additive"
    )
    # And specifically: the anchored user turn is still anchored.
    live_messages = requests[_CONTINUATION_LIVE]
    before_messages = requests[_CONTINUATION_BEFORE]
    assert _anchored_user_message_count(live_messages) >= _anchored_user_message_count(before_messages), json.dumps(
        {"scenario": scenario, "before": before_messages, "live": live_messages}, indent=2, default=str
    )


# ---------------------------------------------------------------------------
# Scenario 5: goal mode
# ---------------------------------------------------------------------------


_GOAL_ID = "goal_prefix_matrix"


def _goal(status: str, summary: str | None) -> GoalRunData:
    return GoalRunData(
        id=_GOAL_ID,
        conversation_id=_CONVERSATION_ID,
        objective="Book a meeting with Contact A at Account 1",
        status=status,
        version=1,
        current_summary=summary,
        created_at=_TURN_ZERO,
        updated_at=_TURN_ZERO,
    )


def _goal_transition_part(
    *,
    seq: int,
    sequence: int,
    started_at: datetime,
    event_type: str,
    before: tuple[str, str | None] | None,
    after: tuple[str, str | None],
) -> ConversationPartData:
    """One persisted ``<goal_transition>`` event, rendered by the real renderer."""
    previous_state_digest = (
        goal_state_digest(render_goal_state(GoalTransitionState(snapshot=GoalSnapshot(goal=_goal(*before)))))
        if before is not None
        else None
    )
    rendered = render_goal_transition(
        event_type=event_type,
        previous_state_digest=previous_state_digest,
        after=GoalTransitionState(snapshot=GoalSnapshot(goal=_goal(*after))),
    )
    assert rendered is not None
    event = build_system_event(
        kind=SystemEventKind.GOAL_TRANSITION,
        trigger_display=rendered.trigger_display,
        body=rendered.body,
        attrs={"goal_id": _GOAL_ID, "transition": event_type},
    )
    return ConversationPartData(
        id=f"goal_transition_{_GOAL_ID}_{sequence}",
        conversation_id=_CONVERSATION_ID,
        part_type=SYSTEM_EVENT_PART_TYPE,
        seq=seq,
        content=event.content,
        extra_metadata=event.extra_metadata,
        started_at=started_at,
    )


def _goal_mode_request_context() -> RuntimeContext:
    request_context = RuntimeContext(memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT)
    add_goal_prompt_blocks(request_context, snapshot=GoalSnapshot(goal=_goal("in_progress", None)))
    return request_context


def _goal_mode_requests() -> list[list[dict[str, Any]]]:
    """Three consecutive goal-mode turns: started, progressed, completed."""
    host = _PromptHost()
    user_texts = ["Book the meeting with Contact A.", "Any progress?", "Is it done?"]
    agent_texts = ["Starting on it now.", "Still waiting on Contact A.", "Confirmed and complete."]
    transitions = [
        ("created", None, ("in_progress", None)),
        ("checkpointed", ("in_progress", None), ("waiting", "Outreach sent; waiting on Contact A.")),
        ("checkpointed", ("waiting", "Outreach sent; waiting on Contact A."), ("completed", "Meeting confirmed.")),
    ]

    requests: list[list[dict[str, Any]]] = []
    committed: list[ConversationPartData] = []
    seq = 0
    for index, (user_text, agent_text, (event_type, before, after)) in enumerate(
        zip(user_texts, agent_texts, transitions, strict=True)
    ):
        sent_at = _TURN_ZERO + timedelta(days=index)
        request_context = _goal_mode_request_context()
        requests.append(
            _assemble(
                host,
                _rebuild(committed),
                live=[_live_user_message(user_text, sent_at)],
                request_context=request_context,
            )
        )
        # Chat preparation persists the turn's user-turn context -- the goal-mode guidance included -- as its replay
        # input.
        turn_input = build_user_turn_input_with_runtime_context(
            user_text,
            prefixes=[],
            context_blocks=extract_persisted_runtime_user_context_blocks(request_context),
        )
        seq += 1
        committed.append(_user_part(seq=seq, started_at=sent_at, text=user_text, enriched_input=turn_input))
        seq += 1
        committed.append(_agent_part(seq=seq, text=agent_text, final=True))
        seq += 1
        committed.append(
            _goal_transition_part(
                seq=seq,
                sequence=index + 1,
                started_at=sent_at + timedelta(seconds=30),
                event_type=event_type,
                before=before,
                after=after,
            )
        )
    return requests


def test_scenario_5_goal_mode_requests_are_strictly_append_only() -> None:
    """Goal mode must cache like plain text: each request is a byte-identical prefix of the next.

    Goal state rides persisted ``<goal_transition>`` events, and the goal-mode guidance rides each goal turn's
    persisted user-turn context, so the live turn and its later replay render the same bytes.
    """
    digests = [_digest(messages) for messages in _goal_mode_requests()]
    _assert_append_only("scenario_5_goal_mode", digests)
    _assert_prefix_never_breaks_in_tools_or_system("scenario_5_goal_mode", digests)


def test_scenario_5_goal_mode_guidance_rides_each_goal_turn_and_never_the_system_prompt() -> None:
    """Fails when the goal-mode guidance reaches the stored system prompt or a trailing message, rides a reminder
    (which the next rebuild drops), or is missing from a goal turn."""
    request_context = _goal_mode_request_context()
    assert request_context.user_prompt_reminder_blocks == []
    assert GOAL_MODE_PROMPT_BLOCK_NAME in request_context.runtime_prompt_blocks

    for messages in _goal_mode_requests():
        assert [message["role"] for message in messages].count(MessageRole.SYSTEM) == 1
        assert messages[0]["content"] == _STATIC_SYSTEM_PROMPT
        assert f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>" in str(messages[-1]["content"])
        for message in messages:
            content = str(message.get("content"))
            assert "<request_context>" not in content
            assert "<active_goal_context>" not in content
            assert "<system_reminders>" not in content


# ---------------------------------------------------------------------------
# Scenario 6: persisted turn input on every turn
# ---------------------------------------------------------------------------


_ENRICHED_TURN_ZERO_INPUT = (
    "<system_reminders>\n<archival_memory>historical context</archival_memory>\n</system_reminders>\n\nTurn 0 question."
)


def _turn_input_requests(turns: int = 6) -> list[list[dict[str, Any]]]:
    """Every turn persists its replay input, as every admitted chat turn does.

    Production applies enrichment to the live turn and persists exactly that
    text as the turn's replay input, so the live bytes and the replayed bytes
    start out identical. Turn 0 carries retrieved context; the rest are plain.
    """
    host = _PromptHost()
    committed: list[ConversationPartData] = []
    requests: list[list[dict[str, Any]]] = []
    seq = 0
    for index in range(turns):
        sent_at = _TURN_ZERO + timedelta(days=index)
        user_text = f"Turn {index} question."
        turn_input = _ENRICHED_TURN_ZERO_INPUT if index == 0 else user_text
        requests.append(_assemble(host, _rebuild(committed), live=[_live_user_message(turn_input, sent_at)]))
        seq += 1
        committed.append(_user_part(seq=seq, started_at=sent_at, text=user_text, enriched_input=turn_input))
        seq += 1
        committed.append(_agent_part(seq=seq, text=f"Answer {index}.", final=True))
    return requests


def test_scenario_6_persisted_turn_input_replays_append_only_as_turns_age() -> None:
    """A replayed user turn renders the same bytes on every later request.

    Every admitted turn persists its replay input, so any rule that re-renders
    an older user turn as it ages rewrites history on every request once the
    conversation is a few turns long, in plain chat with nothing to evict. Each
    request must be a byte-identical prefix of the next, and each user turn's
    content must equal what was sent live.
    """
    requests = _turn_input_requests()
    digests = [_digest(messages) for messages in requests]
    _assert_append_only("scenario_6_turn_input", digests)
    _assert_prefix_never_breaks_in_tools_or_system("scenario_6_turn_input", digests)

    for turn, live_request in enumerate(requests):
        sent = [m["content"] for m in live_request if normalize_role(m.get("role")) == "user"][turn]
        for later in requests[turn + 1 :]:
            replayed = [m["content"] for m in later if normalize_role(m.get("role")) == "user"][turn]
            assert replayed == sent, f"user turn {turn} re-rendered on a later request"


@pytest.mark.parametrize("channel_id", ["C123", "C<123>&"])
def test_channel_prompt_blocks_replay_without_breaking_cache_prefix(channel_id: str) -> None:
    """Changing Slack message IDs must not rewrite earlier turns or the cached system prefix.

    Cross the source adapter, channel request serialization, ordinary request validation,
    prompt routing, hidden turn input, history rebuild and provider cache transformation.
    """
    host = _PromptHost()
    committed: list[ConversationPartData] = []
    requests: list[list[dict[str, Any]]] = []
    for index in range(3):
        message_ts = f"173767800{index}.123456"
        turn = normalize_slack_event(
            {
                "team_id": "T123",
                "event": {
                    "type": "app_mention",
                    "channel": channel_id,
                    "user": "U123",
                    "text": f"<@UAPP> Question {index}",
                    "ts": message_ts,
                    "thread_ts": "1737678000.123456",
                    "credential": "must-not-enter-prompt",
                },
            }
        )
        assert turn is not None
        channel_request = build_runtime_request(turn)
        request = BaseAgentRequest(**channel_request.model_dump(exclude={"agent_ref", "stream"}))
        groups = route_prompt_blocks(request.prompt_blocks)
        context = _request_context()
        add_prompt_block_groups_to_request_context(context, groups)
        sent_at = _TURN_ZERO + timedelta(minutes=index)
        live = _assemble(
            host, _rebuild(committed), live=[_live_user_message(request.message, sent_at)], request_context=context
        )
        requests.append(live)
        content = str(live[-1]["content"])
        assert f"message_ts: {message_ts}" in content
        escaped_channel = "C&lt;123&gt;&amp;" if "<" in channel_id else channel_id
        assert f"channel_id: {escaped_channel}" in content
        assert content.count("<slack_context>") == 1
        assert "must-not-enter-prompt" not in content
        assert "user_id:" not in content
        assert live[0]["content"] == _STATIC_SYSTEM_PROMPT
        persisted = _build_persisted_turn_input(request.message, request_context=context, runtime_prompt_groups=groups)
        replay = extract_turn_input_content(persisted)
        assert isinstance(replay, str)
        committed.extend(
            [
                _user_part(seq=index * 2 + 1, started_at=sent_at, text=request.message, enriched_input=replay),
                _agent_part(seq=index * 2 + 2, text=f"Answer {index}", final=True),
            ]
        )
        # A new rebuilder has only durable parts, with no Slack/request context.
        rebuilt = _assemble(host, _rebuild(committed))
        assert rebuilt[-2]["content"] == content

    digests = [_digest(messages) for messages in requests]
    _assert_append_only("channel_prompt_blocks", digests)
    _assert_prefix_never_breaks_in_tools_or_system("channel_prompt_blocks", digests)


# ---------------------------------------------------------------------------
# Scenario 7: hydration eviction
# ---------------------------------------------------------------------------

_HEAVY_TOOL = "heavy_report"
_HEAVY_CALL_ID = "heavy_call"
_HEAVY_PAYLOAD = "R" * 6000
_HEAVY_OUTPUT = {"payload": _HEAVY_PAYLOAD}
# Seq of turn 0's heavy tool_response part, and the request whose batch evicts it.
_HEAVY_RESULT_SEQ = 4
_EVICTION_BATCH_REQUEST = 3


def _eviction_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[list[dict[str, Any]]], list[list[dict[str, Any]]]]:
    """Five turns; turn 0's oversized tool result is stale from request 3, where a batch evicts it.

    From that request on the scope's persisted watermark covers the result's seq,
    so every later rebuild replays it as the same stub.
    """
    from framework.tools.registry import tool_registry

    monkeypatch.setattr(tool_registry, "is_evictable", lambda name, _tenant_id=None: name == _HEAVY_TOOL, raising=False)

    host = _PromptHost()
    committed: list[ConversationPartData] = []
    requests: list[list[dict[str, Any]]] = []
    seq = 0
    for index in range(5):
        sent_at = _TURN_ZERO + timedelta(days=index)
        user_text = f"Turn {index} question."
        messages = _assemble(host, _rebuild(committed), live=[_live_user_message(user_text, sent_at)])
        # Production replays the scope's evictions on the assembled history right
        # after the live user turn is appended.
        replay_tool_result_evictions(messages, _HEAVY_RESULT_SEQ if index >= _EVICTION_BATCH_REQUEST else None)
        requests.append(messages)

        seq += 1
        committed.append(_user_part(seq=seq, started_at=sent_at, text=user_text))
        if index == 0:
            seq += 1
            committed.append(_agent_part(seq=seq, text="Pulling the report.", call_id="agent_call_0"))
            seq += 1
            committed.append(
                _tool_request_part(
                    seq=seq,
                    call_id=_HEAVY_CALL_ID,
                    tool_name=_HEAVY_TOOL,
                    args={"argument": "full"},
                    parent_call_id="agent_call_0",
                )
            )
            seq += 1
            committed.append(
                _tool_response_part(
                    seq=seq,
                    call_id=_HEAVY_CALL_ID,
                    tool_name=_HEAVY_TOOL,
                    output=_HEAVY_OUTPUT,
                    parent_call_id="agent_call_0",
                )
            )
            seq += 1
            committed.append(_agent_part(seq=seq, text="Report retrieved.", call_id="agent_call_0", final=True))
        else:
            seq += 1
            committed.append(_agent_part(seq=seq, text=f"Answer {index}.", final=True))
    return requests, [_digest(messages) for messages in requests]


def test_scenario_7_hydration_eviction_is_bounded_and_is_a_fixed_point(monkeypatch: pytest.MonkeyPatch) -> None:
    """An eviction batch rewrites one block once.

    Hydration eviction deliberately swaps a large, aged tool result for a small
    stub so the window stays affordable. That is a prefix break by design, so it
    must be bounded to the evicted message -- and the stub must be a fixed
    point. A stub that embedded an age counter, a timestamp, or anything else
    that moved would re-break the same position on every subsequent request and
    the conversation would never cache past it again.
    """
    requests, digests = _eviction_requests(monkeypatch)
    scenario = "scenario_7_hydration_eviction"

    def _tool_content(messages: list[dict[str, Any]]) -> str:
        tool_messages = [m for m in messages if normalize_role(m.get("role")) == "tool"]
        return str(tool_messages[0]["content"]) if tool_messages else ""

    # Attribute the rewrite to eviction and locate the request where it fires:
    # the oversized payload is on the wire until the stub replaces it.
    stubbed = [
        index
        for index, messages in enumerate(requests)
        if _tool_content(messages) and _HEAVY_PAYLOAD not in _tool_content(messages)
    ]
    assert stubbed, "the oversized tool result was never evicted"
    fired_at = stubbed[0]
    assert stubbed == list(range(fired_at, len(requests))), (
        f"eviction must fire once and stay fired; stubbed requests were {stubbed}"
    )
    assert fired_at >= 2, "need at least one clean append-only pair before the eviction"
    assert len(requests) - fired_at >= 2, "need a post-eviction pair to prove the stub is a fixed point"
    assert _HEAVY_TOOL in _tool_content(requests[fired_at])
    assert len(_tool_content(requests[fired_at])) < 2000

    _assert_append_only(scenario, digests[:fired_at])

    tool_block_index = next(
        index for index, block in enumerate(digests[fired_at - 1]) if str(block["label"]).endswith(":tool_result")
    )
    _assert_bounded_change(
        scenario,
        f"request[{fired_at - 1}] -> request[{fired_at}]",
        digests[fired_at - 1],
        digests[fired_at],
        expected_index=tool_block_index,
        mechanism="hydration eviction of a stale oversized tool result",
    )
    # The stub is a fixed point as the result ages further.
    _assert_append_only("scenario_7_eviction_fixed_point", digests[fired_at:])
    _assert_prefix_never_breaks_in_tools_or_system(scenario, digests)


# ---------------------------------------------------------------------------
# Scenario 8: compaction
# ---------------------------------------------------------------------------


class _StubSummarizer:
    """Deterministic stand-in for the summarizing LLM.

    The summarizer is a real ownership boundary (a provider call); the behavior
    under test is where compaction puts the boundary and whether the compacted
    shape then holds still, so the summary text is pinned rather than generated.
    """

    async def create_chat_completion(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="The user asked about several accounts; nothing material changed.")
                )
            ]
        )


async def _compaction_requests() -> list[list[dict[str, Any]]]:
    host = _PromptHost()
    committed: list[ConversationPartData] = []
    seq = 0
    for index in range(5):
        sent_at = _TURN_ZERO + timedelta(days=index)
        seq += 1
        committed.append(_user_part(seq=seq, started_at=sent_at, text=f"Turn {index} question."))
        seq += 1
        committed.append(_agent_part(seq=seq, text=f"Answer {index}.", final=True))

    sent_at = _TURN_ZERO + timedelta(days=5)
    history = _rebuild(committed)
    live = [_live_user_message("Turn 5 question.", sent_at)]

    # Request N: the uncompacted request.
    uncompacted = _assemble(host, history, live=list(live))

    manager = ConversationMemoryManager(
        llm_service=_StubSummarizer(),
        config=MemoryConfig(keep_messages=4),
    )
    # ``conversation_id=None`` + ``persist_checkpoint=False`` runs the real
    # compaction shaping with no checkpoint or system-event database I/O; the
    # shaping is what this scenario measures.
    compacted_history = await manager.compact_history(
        [dict(message) for message in history],
        # A model without native compaction, so the boundary carries a written summary.
        request=SummaryRequest(model="openrouter/openai/gpt-5.4"),
        conversation_id=None,
        persist_checkpoint=False,
        trigger_reason="test",
    )

    # Request N+1: the same turn, now compacted.
    compacted = _assemble(host, compacted_history, live=list(live))

    # Request N+2: the next turn on top of the compacted shape. Compaction just
    # shrank the request, so the following request does not compact again -- the
    # compacted prefix must simply hold still while the turn appends.
    seq += 1
    turn_five = [_user_part(seq=seq, started_at=sent_at, text="Turn 5 question.")]
    seq += 1
    turn_five.append(_agent_part(seq=seq, text="Answer 5.", final=True))
    following = _assemble(
        host,
        compacted_history + _rebuild(turn_five),
        live=[_live_user_message("Turn 6 question.", _TURN_ZERO + timedelta(days=6))],
    )
    return [uncompacted, compacted, following]


async def test_scenario_8_compaction_is_bounded_and_the_compacted_shape_is_stable() -> None:
    """Compaction breaks the prefix once, at the boundary, and then holds still.

    Replacing the older half of the history with a summary is the largest
    deliberate prefix break the runtime performs. It must land at the compaction
    boundary -- the first message block -- with the tools and ``system[]`` prefix
    untouched, and the shape it produces must itself be append-only on the next
    request. A compacted prefix that churned would turn a one-time cost into a
    permanent one.
    """
    requests = await _compaction_requests()
    digests = [_digest(messages) for messages in requests]
    scenario = "scenario_8_compaction"

    boundary = _first_message_index(digests[0])

    # Attribute the rewrite to compaction before bounding it.
    assert "<conversation_summary" not in str(requests[0][1]["content"])
    assert "<conversation_summary" in str(requests[1][1]["content"])

    _assert_bounded_change(
        scenario,
        "request[0] -> request[1]",
        digests[0],
        digests[1],
        expected_index=boundary,
        mechanism="history compaction boundary (summary replaces the older tail)",
    )
    _assert_append_only("scenario_8_compacted_shape_is_stable", digests[1:])
    _assert_prefix_never_breaks_in_tools_or_system(scenario, digests)


# ---------------------------------------------------------------------------
# Scenario 9: cold-restart rebuild
# ---------------------------------------------------------------------------


def _cold_restart_requests() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Assemble turn N live, restart cold, rebuild the same conversation, assemble N+1.

    Returns ``(live_turn_n, rebuilt_turn_n, rebuilt_turn_n_plus_1)``. The middle
    request is the byte-for-byte control: the same turn, assembled from persisted
    parts by a rebuilder that has never seen this conversation.
    """
    host = _PromptHost()
    committed: list[ConversationPartData] = []
    seq = 0
    for index in range(2):
        sent_at = _TURN_ZERO + timedelta(days=index)
        seq += 1
        committed.append(_user_part(seq=seq, started_at=sent_at, text=f"Turn {index} question."))
        seq += 1
        committed.append(_agent_part(seq=seq, text=f"Answer {index}.", final=True))

    # Turn N, assembled live: history from parts, then the executor's own
    # in-memory appends for the turn that is running right now.
    turn_n_at = _TURN_ZERO + timedelta(days=2)
    call_id = "restart_call"
    args = {"argument": "restart", "limit": 5, "note": "café"}
    output = {"status": "ok", "record": {"title": "café", "id": "restart"}}
    live_turn_n = _assemble(
        host,
        _rebuild(committed),
        live=[
            _live_user_message("Turn 2 question.", turn_n_at),
            _live_assistant_tool_call_message(
                call_id=call_id, tool_name="lookup_record", text="Looking that up.", args=args
            ),
            _live_tool_result_message(call_id=call_id, tool_name="lookup_record", output=output),
        ],
    )

    # The turn is persisted.
    seq += 1
    committed.append(_user_part(seq=seq, started_at=turn_n_at, text="Turn 2 question."))
    seq += 1
    committed.append(_agent_part(seq=seq, text="Looking that up.", call_id="agent_call_2"))
    seq += 1
    committed.append(
        _tool_request_part(
            seq=seq, call_id=call_id, tool_name="lookup_record", args=args, parent_call_id="agent_call_2"
        )
    )
    seq += 1
    committed.append(
        _tool_response_part(
            seq=seq, call_id=call_id, tool_name="lookup_record", output=output, parent_call_id="agent_call_2"
        )
    )

    # Cold restart: a brand-new host and a brand-new rebuilder with no warm
    # snapshot, replaying the same turn from parts.
    cold_host = _PromptHost()
    rebuilt_turn_n = _assemble(cold_host, _rebuild(committed))

    seq += 1
    committed.append(_agent_part(seq=seq, text="Record restart is ok.", call_id="agent_call_2", final=True))
    turn_next_at = _TURN_ZERO + timedelta(days=3)
    rebuilt_next = _assemble(
        cold_host, _rebuild(committed), live=[_live_user_message("Turn 3 question.", turn_next_at)]
    )
    return live_turn_n, rebuilt_turn_n, rebuilt_next


def test_scenario_9_cold_restart_rebuild_bytes_equal_live_bytes() -> None:
    """A process restart must not change a single byte of the request.

    A worker that restarts mid-conversation rebuilds the whole history from
    persisted parts with a cold snapshot cache. If those bytes differ at all
    from what the previous process assembled in memory, the first request after
    every deploy or scale event pays a full prefill on every live conversation.
    The ``<sent_at/>`` anchors are the fragile part: they must come from each
    part's immutable ``started_at``, so the cold rebuild reproduces them exactly.
    """
    live_turn_n, rebuilt_turn_n, _ = _cold_restart_requests()
    live_digest, rebuilt_digest = _digest(live_turn_n), _digest(rebuilt_turn_n)

    divergence = first_divergence(live_digest, rebuilt_digest)
    assert divergence["kind"] == "identical", _report(
        "scenario_9_cold_restart",
        "live turn N -> cold-rebuilt turn N",
        live_digest,
        rebuilt_digest,
        divergence,
        "rebuild bytes == live bytes (kind == 'identical')",
    )


def test_scenario_9_cold_restart_is_append_only_across_the_restart() -> None:
    """The turn after the restart extends the pre-restart request, it does not rewrite it."""
    live_turn_n, _, rebuilt_next = _cold_restart_requests()
    digests = [_digest(live_turn_n), _digest(rebuilt_next)]
    _assert_append_only("scenario_9_cold_restart", digests)
    _assert_prefix_never_breaks_in_tools_or_system("scenario_9_cold_restart", digests)


# ---------------------------------------------------------------------------
# Scenario 10: mixed stress
# ---------------------------------------------------------------------------


def _mixed_stress_requests(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    """One conversation exercising tools, persisted turn input, a continuation and an eviction batch together."""
    from framework.tools.registry import tool_registry

    monkeypatch.setattr(tool_registry, "is_evictable", lambda name, _tenant_id=None: name == _HEAVY_TOOL, raising=False)

    host = _PromptHost()
    committed: list[ConversationPartData] = []
    requests: list[list[dict[str, Any]]] = []
    seq = 0
    for index in range(6):
        sent_at = _TURN_ZERO + timedelta(days=index)
        user_text = f"Turn {index} question."
        history = _rebuild(committed)
        enriched = _ENRICHED_TURN_ZERO_INPUT if index == 0 else None
        live: list[dict[str, Any]] = [_live_user_message(enriched or user_text, sent_at, seq=seq + 1)]
        action_part: ConversationPartData | None = None
        if index == 1:
            action_at = sent_at + timedelta(seconds=30)
            action_part = _artifact_action_part(
                seq=seq + 2, started_at=action_at, body="<artifact_action>plan row checked</artifact_action>"
            )
            live.append(
                _live_continuation_message(content=action_part.content, started_at=action_at, seq=action_part.seq)
            )
        messages = _assemble(host, history, live=live)
        replay_tool_result_evictions(messages, _HEAVY_RESULT_SEQ if index >= _EVICTION_BATCH_REQUEST else None)
        requests.append(messages)

        seq += 1
        committed.append(_user_part(seq=seq, started_at=sent_at, text=user_text, enriched_input=enriched))
        if action_part is not None:
            seq += 1
            committed.append(action_part)
        if index == 0:
            seq += 1
            committed.append(_agent_part(seq=seq, text="Pulling the report.", call_id="agent_call_0"))
            seq += 1
            committed.append(
                _tool_request_part(
                    seq=seq,
                    call_id=_HEAVY_CALL_ID,
                    tool_name=_HEAVY_TOOL,
                    args={"argument": "full"},
                    parent_call_id="agent_call_0",
                )
            )
            seq += 1
            committed.append(
                _tool_response_part(
                    seq=seq,
                    call_id=_HEAVY_CALL_ID,
                    tool_name=_HEAVY_TOOL,
                    output=_HEAVY_OUTPUT,
                    parent_call_id="agent_call_0",
                )
            )
            seq += 1
            committed.append(_agent_part(seq=seq, text="Report retrieved.", call_id="agent_call_0", final=True))
        else:
            seq += 1
            committed.append(_agent_part(seq=seq, text=f"Answer {index}.", final=True))
    return requests


def test_scenario_10_mixed_stress_attributes_every_divergence_to_one_mechanism(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With every mechanism live at once, each break is still one documented break.

    Scenarios 1-9 isolate one mechanism each. Real conversations run them
    together, and the failure this catches is an *interaction*: two mechanisms
    that are individually bounded rewriting the same request, or one firing at a
    position the other already moved. Every consecutive pair here must be either
    a pure append or a single ``changed`` block attributable to an eviction
    batch -- and never, under any combination, a break in ``tools`` or
    ``system[]``.
    """
    requests = _mixed_stress_requests(monkeypatch)
    digests = [_digest(messages) for messages in requests]
    scenario = "scenario_10_mixed_stress"

    _assert_prefix_never_breaks_in_tools_or_system(scenario, digests)

    changed_pairs: list[tuple[int, dict[str, Any]]] = []
    for index in range(len(digests) - 1):
        previous, current = digests[index], digests[index + 1]
        divergence = first_divergence(previous, current)
        pair = f"request[{index}] -> request[{index + 1}]"
        if divergence["kind"] == "appended":
            assert divergence["index"] is not None and divergence["index"] >= len(previous), _report(
                scenario, pair, previous, current, divergence, f"index >= len(previous) == {len(previous)}"
            )
            continue
        assert divergence["kind"] == "changed", _report(
            scenario, pair, previous, current, divergence, "kind in {'appended', 'changed'}"
        )
        # A bounded rewrite: everything before it survives byte-identical.
        assert [block["sha256"] for block in previous[: divergence["index"]]] == [
            block["sha256"] for block in current[: divergence["index"]]
        ], _report(scenario, pair, previous, current, divergence, "prefix before the rewrite is byte-identical")
        changed_pairs.append((index, divergence))

    # One documented mechanism fires in this conversation, once. Every rewrite
    # must be it; an unattributed rewrite is the interaction bug this scenario
    # exists to catch.
    attributed: dict[str, int] = {}
    for index, divergence in changed_pairs:
        pair = f"request[{index}] -> request[{index + 1}]"
        before, after = requests[index], requests[index + 1]
        mechanism = _attribute_mechanism(before, after, divergence)
        assert mechanism is not None, _report(
            scenario, pair, digests[index], digests[index + 1], divergence, "attributable to a documented mechanism"
        )
        assert mechanism not in attributed, _report(
            scenario, pair, digests[index], digests[index + 1], divergence, f"{mechanism} already fired once"
        )
        attributed[mechanism] = index

    assert set(attributed) == {"hydration_eviction"}, json.dumps(
        {"scenario": scenario, "attributed": attributed}, indent=2, default=str
    )


def _anchored_user_message_count(messages: list[dict[str, Any]]) -> int:
    """User messages carrying a rendered ``<sent_at/>`` anchor."""
    return sum(
        1
        for message in messages
        if normalize_role(message.get("role")) == "user" and str(message.get("content")).startswith("<turn_context>")
    )


def _attribute_mechanism(
    before: list[dict[str, Any]], after: list[dict[str, Any]], divergence: dict[str, Any]
) -> str | None:
    """Name the one documented mechanism that explains a bounded rewrite.

    Each mechanism leaves a distinct, observable trace in the request it
    rewrote, so attribution reads the trace rather than trusting a position.
    """

    def _tool_payloads(messages: list[dict[str, Any]]) -> list[str]:
        return [str(m.get("content")) for m in messages if normalize_role(m.get("role")) == "tool"]

    if any(_HEAVY_PAYLOAD in payload for payload in _tool_payloads(before)) and not any(
        _HEAVY_PAYLOAD in payload for payload in _tool_payloads(after)
    ):
        return "hydration_eviction"
    return None


# ---------------------------------------------------------------------------
# Scenario 11: wall-clock sentinel
# ---------------------------------------------------------------------------


def _wall_clock_sentinel_parts() -> list[ConversationPartData]:
    """One conversation covering every part shape a rebuild renders."""
    return [
        _user_part(seq=1, started_at=_TURN_ZERO, text="Pull the shipment report."),
        _agent_part(seq=2, text="Pulling it now.", call_id="agent_call_0", parent_call_id=_SUB_CALL_ID),
        _tool_request_part(
            seq=3,
            call_id=_HEAVY_CALL_ID,
            tool_name=_HEAVY_TOOL,
            args={"argument": "full"},
            parent_call_id="agent_call_0",
        ),
        _tool_response_part(
            seq=4,
            call_id=_HEAVY_CALL_ID,
            tool_name=_HEAVY_TOOL,
            output=_HEAVY_OUTPUT,
            parent_call_id="agent_call_0",
        ),
        _artifact_action_part(
            seq=5,
            started_at=_TURN_ZERO + timedelta(seconds=30),
            body="<artifact_action>plan row checked</artifact_action>",
        ),
        _agent_part(seq=6, text="Report retrieved.", call_id="agent_call_0", final=True),
    ]


def test_scenario_11_no_rendered_byte_comes_from_a_wall_clock() -> None:
    """Every anchor must come from a part's immutable ``started_at``.

    Scenarios 1-10 compare consecutive requests to each other, which catches a
    clock read only when it happens to change between two assemblies. This one
    catches it directly: replace the rebuilders' ``datetime`` with a sentinel
    clock and assert none of its digits reach the rendered bytes. A clock read
    anywhere in a rebuild changes the rendered bytes on every request, which is
    the exact failure the ``<sent_at/>`` design exists to remove.

    Both rebuild paths are covered, because they are separate implementations:
    the root ``_HistoryRebuilder`` and ``build_sub_agent_scoped_history``.
    """
    sentinel = datetime(2999, 12, 31, 23, 59, 59)

    class _SentinelDatetimeMeta(type):
        def __instancecheck__(cls, instance: Any) -> bool:
            # Stay transparent to the rebuilders' ``isinstance(x, datetime)``
            # guards; only the clock constructors are replaced.
            return isinstance(instance, datetime)

    class _SentinelDatetime(metaclass=_SentinelDatetimeMeta):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return sentinel if tz is None else sentinel.replace(tzinfo=tz)

        @classmethod
        def utcnow(cls) -> datetime:
            return sentinel

        @classmethod
        def today(cls) -> datetime:
            return sentinel

    parts = _wall_clock_sentinel_parts()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(history_rebuilder_module, "datetime", _SentinelDatetime)
        root_rendered = json.dumps(_rebuild(parts), default=str)
        scoped_rendered = json.dumps(build_sub_agent_scoped_history(list(parts)), default=str)

    assert "2999" not in root_rendered, "the root rebuild rendered a wall-clock-derived byte"
    assert "2999" not in scoped_rendered, "the scoped rebuild rendered a wall-clock-derived byte"
    # ...and the anchors that ARE rendered came from the part rows, so the
    # assertions above are not vacuous.
    assert f'<sent_at utc=\\"{_TURN_ZERO.isoformat()}+00:00\\"' in root_rendered
