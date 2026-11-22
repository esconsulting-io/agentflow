"""Compare event tagging, isolated merge failures and exact variant options.

Real run ownership, selected-winner persistence and whole-turn cancellation
belong to test_conversation_run_lifecycle's funded PostgreSQL/SDK flow. This
module exercises only the independent wire/projection and option contracts.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from typing import Any

from pydantic import ValidationError
import pytest

from app.endpoints.execution import (
    _build_runtime_kwargs,
    _clone_runtime_context_for_variant,
    _compare_group_id,
    _compare_variant_guardrail_targets,
    _compare_variant_root_call_id,
    _CompareVariantSlot,
    _merged_compare_variant_stream,
    _variant_runtime_kwargs,
)
from app.endpoints.shared import BaseAgentRequest, ChatResponseVariant
from framework.database.base import compare_variant_group, compare_variant_index
from framework.execution.runtime_context import RuntimeContext
from framework.guardrails.prompt_block import PromptGuardrailJob
from framework.llm.reasoning import ReasoningConfig
from framework.models.executable import Event, EventMetadata, EventType
from framework.services.agent_chat_runtime import is_root_error_event
from framework.streaming.event_json import event_to_public_dict

AGENT_DEFAULT_MODEL = "openai/gpt-5.5"
TURN_ROOT_CALL_ID = "call_root"
GROUP_ID = _compare_group_id(TURN_ROOT_CALL_ID)


def _delta(root_call_id: str, content: str, *, seq: int = 1) -> Event:
    return Event.delta(call_id=root_call_id, content=content, root_call_id=root_call_id, seq=seq)


async def _events(*events: Event) -> AsyncIterator[Event]:
    for event in events:
        yield event


async def _failing_events(exc: Exception, *, before: Event | None = None) -> AsyncIterator[Event]:
    if before is not None:
        yield before
    raise exc


async def _drain(stream: AsyncIterator[Any]) -> list[Any]:
    return [event async for event in stream]


@pytest.mark.asyncio
async def test_every_event_carries_its_variant_index_and_group():
    merged = _merged_compare_variant_stream(
        variant_streams=[
            (0, TURN_ROOT_CALL_ID, _events(_delta(TURN_ROOT_CALL_ID, "A"))),
            (1, "call_root__v1", _events(_delta("call_root__v1", "B"))),
        ],
        compare_group_id=GROUP_ID,
    )

    events = await _drain(merged)

    # Assert on the serialized frame: the client never sees the Event object,
    # and the serializer whitelists fields, so identity that survives in memory
    # can still be dropped on the way out.
    frames = [event_to_public_dict(event) for event in events]
    assert {frame["metadata"]["compare_group_id"] for frame in frames} == {GROUP_ID}
    by_content = {frame["content"]: frame for frame in frames}
    assert by_content["A"]["metadata"]["variant_index"] == 0
    assert by_content["A"]["root_call_id"] == TURN_ROOT_CALL_ID
    assert by_content["B"]["metadata"]["variant_index"] == 1
    assert by_content["B"]["root_call_id"] == "call_root__v1"


@pytest.mark.asyncio
async def test_live_variant_tags_match_what_a_reload_rebuilds():
    """A refresh must regroup the cards exactly as the live stream grouped them."""
    merged = _merged_compare_variant_stream(
        variant_streams=[(2, "call_root__v2", _events(_delta("call_root__v2", "C")))],
        compare_group_id=GROUP_ID,
    )

    frame = event_to_public_dict((await _drain(merged))[0])

    assert frame["metadata"]["variant_index"] == compare_variant_index("call_root__v2")
    assert frame["metadata"]["compare_group_id"] == compare_variant_group("call_root__v2")


def test_the_group_key_is_the_variant_base_handle():
    assert _compare_group_id("agent_397500f5") == compare_variant_group("agent_397500f5")
    assert _compare_group_id("agent_397500f5") == "agent_397500f5"


@pytest.mark.asyncio
async def test_tagging_preserves_the_events_own_metadata():
    nested_tool_event = Event.delta(
        call_id="tool_call",
        content="chunk",
        parent_call_id="call_root__v1",
        root_call_id="call_root__v1",
        metadata=EventMetadata(display_name="Web Search", additional_data={"live_output": True}),
        seq=7,
    )

    merged = _merged_compare_variant_stream(
        variant_streams=[(1, "call_root__v1", _events(nested_tool_event))],
        compare_group_id=GROUP_ID,
    )

    frame = event_to_public_dict((await _drain(merged))[0])

    assert frame["metadata"]["display_name"] == "Web Search"
    assert frame["metadata"]["live_output"] is True
    assert frame["metadata"]["variant_index"] == 1
    # A nested execution keeps its own identity; only the variant tags are added.
    assert frame["call_id"] == "tool_call"
    assert frame["root_call_id"] == "call_root__v1"


@pytest.mark.asyncio
async def test_an_event_without_metadata_is_still_demultiplexable():
    bare = Event(type=EventType.DELTA, call_id="call_root__v1", content="x", seq=3)

    merged = _merged_compare_variant_stream(
        variant_streams=[(1, "call_root__v1", _events(bare))],
        compare_group_id=GROUP_ID,
    )

    frame = event_to_public_dict((await _drain(merged))[0])

    assert frame["metadata"]["variant_index"] == 1
    assert frame["metadata"]["compare_group_id"] == GROUP_ID


@pytest.mark.asyncio
async def test_failed_primary_preserves_variant_scoped_error_wire():
    merged = _merged_compare_variant_stream(
        variant_streams=[
            (
                0,
                TURN_ROOT_CALL_ID,
                _failing_events(RuntimeError("variant exploded"), before=_delta(TURN_ROOT_CALL_ID, "partial")),
            )
        ],
        compare_group_id=GROUP_ID,
    )

    events = await _drain(merged)

    error_event = events[-1]
    assert is_root_error_event(error_event, TURN_ROOT_CALL_ID)
    assert error_event["call_id"] == TURN_ROOT_CALL_ID
    assert error_event["root_call_id"] == TURN_ROOT_CALL_ID
    assert error_event["content"]["error_type"] == "RuntimeError"
    assert error_event["content"]["error_message"] == "We couldn't complete your request. Please try again."
    assert error_event["content"]["error_category"] == "internal_error"
    assert error_event["metadata"]["variant_index"] == 0


@pytest.mark.asyncio
async def test_variant_failure_diagnostics_stay_out_of_the_public_error():
    secret = "sk-livekey1234567890abcdef"  # pragma: allowlist secret

    merged = _merged_compare_variant_stream(
        variant_streams=[(0, TURN_ROOT_CALL_ID, _failing_events(RuntimeError(f"upstream rejected api_key={secret}")))],
        compare_group_id=GROUP_ID,
    )

    error_event = (await _drain(merged))[-1]

    assert secret not in json.dumps(error_event)
    assert error_event["content"]["error_message"] == "We couldn't complete your request. Please try again."
    assert error_event["content"]["error_type"] == "RuntimeError"
    assert error_event["content"]["error_category"] == "internal_error"
    assert error_event["content"]["request_id"] == TURN_ROOT_CALL_ID


@pytest.mark.asyncio
async def test_one_variant_failing_does_not_abort_the_others():
    merged = _merged_compare_variant_stream(
        variant_streams=[
            (
                0,
                TURN_ROOT_CALL_ID,
                _failing_events(RuntimeError("variant exploded"), before=_delta(TURN_ROOT_CALL_ID, "partial")),
            ),
            (1, "call_root__v1", _events(_delta("call_root__v1", "B"), _delta("call_root__v1", "B2", seq=2))),
        ],
        compare_group_id=GROUP_ID,
    )

    events = await _drain(merged)

    surviving = [event for event in events if isinstance(event, Event) and event.root_call_id == "call_root__v1"]
    assert [event.content for event in surviving] == ["B", "B2"]

    failed = [event for event in events if isinstance(event, dict)]
    assert [event["type"] for event in failed] == ["error"]
    assert failed[0]["root_call_id"] == TURN_ROOT_CALL_ID


@pytest.mark.asyncio
async def test_slow_variant_does_not_block_a_fast_one():
    async def slow() -> AsyncIterator[Event]:
        await asyncio.sleep(0.05)
        yield _delta(TURN_ROOT_CALL_ID, "slow")

    merged = _merged_compare_variant_stream(
        variant_streams=[
            (0, TURN_ROOT_CALL_ID, slow()),
            (1, "call_root__v1", _events(_delta("call_root__v1", "fast"))),
        ],
        compare_group_id=GROUP_ID,
    )

    events = await _drain(merged)

    assert [event.content for event in events] == ["fast", "slow"]


@pytest.mark.asyncio
async def test_abandoning_the_merged_stream_cancels_the_variant_pumps():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def long_running() -> AsyncIterator[Event]:
        yield _delta(TURN_ROOT_CALL_ID, "first")
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        yield _delta(TURN_ROOT_CALL_ID, "second", seq=2)

    merged = _merged_compare_variant_stream(
        variant_streams=[(0, TURN_ROOT_CALL_ID, long_running())],
        compare_group_id=GROUP_ID,
    )

    assert (await merged.__anext__()).content == "first"
    await started.wait()
    await merged.aclose()

    assert cancelled.is_set()


def test_variant_roots_preserve_public_turn_identity():
    assert _compare_variant_root_call_id("call_root", 0) == "call_root"
    assert _compare_variant_root_call_id("call_root", 1) == "call_root__v1"
    assert _compare_variant_root_call_id("call_root", 2) == "call_root__v2"


def test_variant_overrides_win_over_the_turn_settings():
    base = {"model": "openai/gpt-5.5", "temperature": 0.2, "user_id": "u1"}

    overridden = _variant_runtime_kwargs(
        base,
        ChatResponseVariant(model="anthropic/claude-opus-4-8", temperature=1.1),
        agent_default_model=AGENT_DEFAULT_MODEL,
    )

    assert overridden["model"] == "anthropic/claude-opus-4-8"
    assert overridden["temperature"] == 1.1
    assert overridden["user_id"] == "u1"


def test_unset_variant_fields_fall_back_to_the_turn_settings():
    base = {"model": "openai/gpt-5.5", "temperature": 0.2}

    only_model = _variant_runtime_kwargs(
        base, ChatResponseVariant(model="xai/grok-4"), agent_default_model=AGENT_DEFAULT_MODEL
    )
    assert only_model == {"model": "xai/grok-4", "temperature": 0.2}

    empty = _variant_runtime_kwargs(base, ChatResponseVariant(), agent_default_model=AGENT_DEFAULT_MODEL)
    assert empty == base


def _compare_turn_variant_kwargs(
    *, agent_default_model: str = AGENT_DEFAULT_MODEL, **turn_overrides: Any
) -> list[dict[str, Any]]:
    """Validate one compare request and build each variant's kwargs the way the chat endpoint does."""
    request = BaseAgentRequest.model_validate(
        {"message": "Compare these", "message_id": "msg-1", "stream": True, **turn_overrides}
    )
    base = _build_runtime_kwargs(request, user_id="u1", include_capability_overrides=True, include_llm_overrides=True)
    assert request.response_variants is not None
    return [
        _variant_runtime_kwargs(base, variant, agent_default_model=agent_default_model)
        for variant in request.response_variants
    ]


def test_a_variant_carries_its_own_reasoning_not_the_turns():
    _, other = _compare_turn_variant_kwargs(
        model="openai/gpt-5.5",
        reasoning={"mode": "effort", "effort": "high"},
        response_variants=[
            {},
            {"model": "anthropic/claude-opus-4-8", "reasoning": {"mode": "effort", "effort": "low"}},
        ],
    )

    assert other["model"] == "anthropic/claude-opus-4-8"
    assert other["reasoning"] == ReasoningConfig(mode="effort", effort="low")
    assert "reasoning_effort" not in other


def test_a_different_model_variant_does_not_inherit_the_turns_reasoning():
    same_as_turn, same_model, other = _compare_turn_variant_kwargs(
        model="openai/gpt-5.5",
        reasoning={"mode": "effort", "effort": "high"},
        response_variants=[{}, {"model": "openai/gpt-5.5"}, {"model": "anthropic/claude-opus-4-8"}],
    )

    turn_reasoning = ReasoningConfig(mode="effort", effort="high")
    assert same_as_turn["reasoning"] == turn_reasoning
    assert same_model["reasoning"] == turn_reasoning
    assert other["model"] == "anthropic/claude-opus-4-8"
    assert "reasoning" not in other
    assert "reasoning_effort" not in other


def test_a_variant_naming_the_agent_default_model_inherits_the_turns_reasoning():
    """With no turn-level model the turn runs the agent default; naming that model is not a different model."""
    same_model, other = _compare_turn_variant_kwargs(
        agent_default_model="openai/gpt-5.5",
        reasoning={"mode": "effort", "effort": "high"},
        response_variants=[{"model": "openai/gpt-5.5"}, {"model": "anthropic/claude-opus-4-8"}],
    )

    assert same_model["model"] == "openai/gpt-5.5"
    assert same_model["reasoning"] == ReasoningConfig(mode="effort", effort="high")
    assert other["model"] == "anthropic/claude-opus-4-8"
    assert "reasoning" not in other


def test_a_variant_rejects_an_invalid_reasoning_payload():
    with pytest.raises(ValidationError, match="reasoning effort mode requires an effort"):
        ChatResponseVariant.model_validate({"model": "anthropic/claude-opus-4-8", "reasoning": {"mode": "effort"}})


def test_building_variant_kwargs_does_not_mutate_the_shared_base():
    base = {"model": "openai/gpt-5.5", "temperature": 0.2}

    _variant_runtime_kwargs(
        base, ChatResponseVariant(model="xai/grok-4", temperature=1.9), agent_default_model=AGENT_DEFAULT_MODEL
    )

    assert base == {"model": "openai/gpt-5.5", "temperature": 0.2}


def test_variant_context_is_isolated_from_the_prepared_context():
    prepared = RuntimeContext(user_name="Ada", agent_response_preferences={"voice": "warm"})

    clone = _clone_runtime_context_for_variant(prepared)
    clone.agent_response_preferences["voice"] = "terse"
    clone.user_name = "Grace"

    assert prepared.agent_response_preferences == {"voice": "warm"}
    assert prepared.user_name == "Ada"


def test_guardrail_targets_cover_every_variant_beyond_the_first():
    slots = [
        _CompareVariantSlot(
            0, "call_root", 52, RuntimeContext(), ChatResponseVariant(), "primary_private", asyncio.Event()
        ),
        _CompareVariantSlot(
            1, "call_root__v1", 65587, RuntimeContext(), ChatResponseVariant(), "call_root__v1", asyncio.Event()
        ),
        _CompareVariantSlot(
            2, "call_root__v2", 131123, RuntimeContext(), ChatResponseVariant(), "call_root__v2", asyncio.Event()
        ),
    ]

    # Variant 0 is already the job's primary target, so it is not repeated here.
    assert _compare_variant_guardrail_targets(slots) == (("call_root__v1", 65587), ("call_root__v2", 131123))


def test_guardrail_job_applies_one_verdict_to_every_variant():
    job = PromptGuardrailJob(
        tenant="t",
        user_id="u",
        agent_id="a",
        conversation_id="c",
        message_id="m",
        root_call_id="call_root",
        run_id="r",
        user_text="hi",
        target_user_seq=0,
        target_assistant_seq=52,
        dialogue=(),
        variant_targets=(("call_root__v1", 65587),),
    )

    assert job.all_targets == (("call_root", 52), ("call_root__v1", 65587))


def test_single_completion_guardrail_job_targets_only_itself():
    job = PromptGuardrailJob(
        tenant="t",
        user_id="u",
        agent_id="a",
        conversation_id="c",
        message_id="m",
        root_call_id="call_root",
        run_id="r",
        user_text="hi",
        target_user_seq=0,
        target_assistant_seq=52,
        dialogue=(),
    )

    assert job.all_targets == (("call_root", 52),)
