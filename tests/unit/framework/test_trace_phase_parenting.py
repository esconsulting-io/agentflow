"""Parenting contract for phases synthesized from already-recorded timestamps.

``completed_phase_events`` builds ``reasoning_output`` / ``text_output`` /
``finalize_execution`` long after the work they describe finished, so their
parent cannot be read off whatever happens to be open at construction time.
These tests drive the real emitters — ``Agent._process_chat_turn`` over a real
``Agent.chat`` stream, and ``Executable.run`` — and assert the recorded
interval, not the construction moment, decides the parent.
"""

from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.agents._models import ChatTurnPayload
from framework.agents.agent import Agent
from framework.agents.trace_phases import TracePhase
from framework.models.enums import ExecutionType
from framework.models.executable import (
    RESULT_SEGMENT_BOUNDARY_KEY,
    Event,
    EventMetadata,
    EventType,
    Executable,
    ExecutionContext,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _stub_trace_phase_persistence(monkeypatch):
    persistence = AsyncMock()
    monkeypatch.setattr("framework.agents.trace_phases.ExecutionService.record_trace_phase", persistence)
    return persistence


class _NoopResponseChain:
    def prepare_metadata(self) -> dict:
        return {}

    async def record(self, _metadata: dict) -> None:
        return None


def _delta_chunk(**delta_fields) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(**delta_fields), finish_reason=None)])


class _ReasoningThenTextLLMService:
    """Streams provider reasoning deltas, then answer deltas, then finishes."""

    async def create_response(self, **_kwargs):
        async def _stream():
            yield _delta_chunk(reasoning_content="I should ")
            yield _delta_chunk(reasoning_content="check the calendar.")
            yield _delta_chunk(content="You have ")
            yield _delta_chunk(content="two meetings.")
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="stop")])

        return _stream()


def _phase_starts(events: list[Event]) -> dict[str, Event]:
    """Map phase name -> its START event (each phase name is emitted once here)."""
    starts: dict[str, Event] = {}
    for event in events:
        additional_data = (event.metadata.additional_data if event.metadata else None) or {}
        if event.type == EventType.START and additional_data.get("trace_phase") is True:
            phase_name = additional_data["phase_name"]
            assert phase_name not in starts, f"phase {phase_name} emitted more than once"
            starts[phase_name] = event
    return starts


def _phase_events(events: list[Event], phase_name: str) -> list[Event]:
    return [
        event
        for event in events
        if ((event.metadata.additional_data if event.metadata else None) or {}).get("phase_name") == phase_name
    ]


def _parent_phase_name(events: list[Event], phase_name: str) -> str | None:
    """Resolve a phase's parent to the *name* of the phase that contains it.

    Returns ``None`` when the parent is not a phase at all (i.e. the phase hangs
    directly off the agent call), so a wrong-parent mutation reads as a wrong
    name rather than an opaque id mismatch.
    """
    names_by_call_id = {event.call_id: name for name, event in _phase_starts(events).items()}
    parents = {event.parent_call_id for event in _phase_events(events, phase_name)}
    assert len(parents) == 1, f"{phase_name} START/END disagree on parent: {parents}"
    return names_by_call_id.get(parents.pop())


async def _drive_chat_turn(agent: Agent, context: ExecutionContext) -> tuple[list[Event], object]:
    events: list[Event] = []
    result = None
    async for event, maybe_result in agent._process_chat_turn(
        context,
        response_chain=_NoopResponseChain(),
        tools=[],
    ):
        if event is not None:
            events.append(event)
        if maybe_result is not None:
            result = maybe_result
    return events, result


@pytest.mark.asyncio
async def test_streamed_text_and_reasoning_nest_under_the_phase_that_streamed_them():
    """The real turn loop over a real ``Agent.chat`` stream.

    ``reasoning_output`` / ``text_output`` are constructed after ``chat()`` has
    exhausted — by then ``stream_model_response`` has ended and
    ``record_response_chain`` has opened *and* closed. Both must still name the
    stream phase, because that is the phase that was open while the deltas whose
    timestamps they carry actually arrived.
    """
    agent = Agent(
        name="TracePhaseParentAgent",
        llm_service=_ReasoningThenTextLLMService(),
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.0},
    )
    context = ExecutionContext(
        call_id="agent_call",
        root_call_id="agent_call",
        conversation_history=[{"role": "user", "content": "What is on my calendar?"}],
    )

    events, result = await _drive_chat_turn(agent, context)

    # The stream reached its success path: both channels produced real output.
    assert result is not None
    assert result.content == "You have two meetings."
    assert result.reasoning == "I should check the calendar."

    assert _parent_phase_name(events, "reasoning_output") == "stream_model_response"
    assert _parent_phase_name(events, "text_output") == "stream_model_response"
    # ...and not the agent call, nor the phase that merely happened to be the
    # most recent one to close before the synthesized phases were built.
    stream_call_id = _phase_starts(events)["stream_model_response"].call_id
    for phase_name in ("reasoning_output", "text_output"):
        assert {event.parent_call_id for event in _phase_events(events, phase_name)} == {stream_call_id}


@pytest.mark.asyncio
async def test_text_output_boundary_marker_names_the_owning_executable():
    """The result-segment boundary must not ride on ``parent_call_id``.

    ``text_output`` now nests under the stream phase, so ``Executable.run`` can
    no longer recognise its own turn boundary by parentage. The marker carries
    the owning call id instead.
    """
    agent = Agent(
        name="TracePhaseBoundaryAgent",
        llm_service=_ReasoningThenTextLLMService(),
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.0},
    )
    context = ExecutionContext(
        call_id="agent_call_boundary",
        root_call_id="agent_call_boundary",
        conversation_history=[{"role": "user", "content": "What is on my calendar?"}],
    )

    events, result = await _drive_chat_turn(agent, context)

    assert result is not None and result.content == "You have two meetings."
    text_end = next(event for event in _phase_events(events, "text_output") if event.type == EventType.END)
    assert text_end.metadata.additional_data[RESULT_SEGMENT_BOUNDARY_KEY] == "agent_call_boundary"
    assert text_end.parent_call_id != "agent_call_boundary"


@pytest.mark.asyncio
async def test_phase_open_at_the_first_delta_but_closed_before_the_last_is_not_the_parent(monkeypatch):
    """Parentage follows the recorded interval, not open order at its start.

    ``provider_reasoning_stream`` opens before the first answer delta and closes
    while answer text is still arriving. Picking the innermost phase open when
    the interval *started* would make a phase that ends mid-child the parent of
    that child — the overlap bug already hit in the LiteLLM spans. ``text_output``
    must fall back to the phase that spans the whole interval, while
    ``reasoning_output`` — genuinely contained by the inner phase — keeps it.
    """
    agent = Agent(name="OverlapAgent")
    context = ExecutionContext(
        call_id="overlap_call",
        root_call_id="overlap_call",
        conversation_id="conv_overlap",
        message_id="message_overlap",
    )

    async def fake_chat(**_kwargs):
        outer = TracePhase.start(context, "stream_model_response", "Stream model response")
        yield outer.start_event(), None
        inner = TracePhase.start(context, "provider_reasoning_stream", "Provider reasoning stream")
        yield inner.start_event(), None
        yield (
            Event.delta(
                call_id="overlap_call",
                content="I should check.",
                root_call_id="overlap_call",
                metadata=EventMetadata(content_type="reasoning"),
                seq=context.next_seq(),
            ),
            None,
        )
        yield (
            Event.delta(
                call_id="overlap_call", content="You have ", root_call_id="overlap_call", seq=context.next_seq()
            ),
            None,
        )
        yield inner.end_event(context), None
        yield (
            Event.delta(
                call_id="overlap_call", content="two meetings.", root_call_id="overlap_call", seq=context.next_seq()
            ),
            None,
        )
        yield outer.end_event(context), None
        yield (
            None,
            ChatTurnPayload(
                final_response="You have two meetings.",
                tool_calls=[],
                reasoning_summary="I should check.",
                thinking_blocks=None,
                reasoning_items=None,
                streamed_artifact_ids=[],
            ),
        )

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", AsyncMock())

    events, result = await _drive_chat_turn(agent, context)

    assert result is not None
    assert result.content == "You have two meetings."
    assert _parent_phase_name(events, "text_output") == "stream_model_response"
    assert _parent_phase_name(events, "reasoning_output") == "provider_reasoning_stream"


@pytest.mark.asyncio
async def test_phase_with_nothing_open_around_it_attaches_to_the_agent_call(monkeypatch):
    """A turn whose text never streamed has no enclosing phase — and must say so.

    A ``chat`` override that returns its answer only on the terminal payload
    makes the turn loop synthesize the text delta *after* every phase has
    closed. The recorded interval is genuinely outside all of them, so
    ``text_output`` belongs to the agent call itself.
    """
    agent = Agent(name="NoEnclosingPhaseAgent")
    context = ExecutionContext(
        call_id="flat_call",
        root_call_id="flat_call",
        conversation_id="conv_flat",
        message_id="message_flat",
    )

    async def fake_chat(**_kwargs):
        phase = TracePhase.start(context, "stream_model_response", "Stream model response")
        yield phase.start_event(), None
        yield phase.end_event(context), None
        yield (
            None,
            ChatTurnPayload(
                final_response="Delegated answer.",
                tool_calls=[],
                reasoning_summary=None,
                thinking_blocks=None,
                reasoning_items=None,
                streamed_artifact_ids=[],
            ),
        )

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", AsyncMock())

    events, result = await _drive_chat_turn(agent, context)

    assert result is not None
    assert result.content == "Delegated answer."
    assert _parent_phase_name(events, "text_output") is None
    assert {event.parent_call_id for event in _phase_events(events, "text_output")} == {"flat_call"}


@pytest.mark.asyncio
async def test_text_repaired_after_the_stream_closed_outgrows_the_stream_phase(monkeypatch):
    """Divergence repair extends the interval past the phase that streamed it.

    ``chat`` streamed only part of its answer; the terminal payload carries the
    rest, so the turn loop appends the missing suffix and pushes
    ``content_completed_at`` beyond the stream phase's end. The stream phase no
    longer covers the whole recorded interval and must not be named as the
    parent of a span that outlives it.
    """
    agent = Agent(name="DivergenceRepairAgent")
    context = ExecutionContext(
        call_id="repair_call",
        root_call_id="repair_call",
        conversation_id="conv_repair",
        message_id="message_repair",
    )

    async def fake_chat(**_kwargs):
        phase = TracePhase.start(context, "stream_model_response", "Stream model response")
        yield phase.start_event(), None
        yield (
            Event.delta(call_id="repair_call", content="You have ", root_call_id="repair_call", seq=context.next_seq()),
            None,
        )
        yield phase.end_event(context), None
        yield (
            None,
            ChatTurnPayload(
                final_response="You have two meetings.",
                tool_calls=[],
                reasoning_summary=None,
                thinking_blocks=None,
                reasoning_items=None,
                streamed_artifact_ids=[],
            ),
        )

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", AsyncMock())

    events, result = await _drive_chat_turn(agent, context)

    # The repair path really ran: the suffix was appended after the stream closed.
    assert result is not None
    assert result.content == "You have two meetings."
    assert _parent_phase_name(events, "text_output") is None
    assert {event.parent_call_id for event in _phase_events(events, "text_output")} == {"repair_call"}


class _BodyPhaseAgent(Executable):
    """An agent body that opens and closes a phase before it finishes."""

    _role = ExecutionType.AGENT

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        phase = TracePhase.start(context, "build_prompt_and_tools", "Build prompt and tools")
        yield phase.start_event()
        yield Event.delta(call_id=context.call_id, content="done", seq=context.next_seq())
        yield phase.end_event(context)


@pytest.mark.asyncio
async def test_finalize_execution_belongs_to_the_call_because_nothing_encloses_it():
    """``finalize_execution`` measures ``run``'s ``finally`` block.

    That block runs after ``aclosing(self._do(...))`` has closed the body, so
    every phase the body opened has already ended and the executable call itself
    is what contains the work. This pins the ordering that claim rests on: if
    finalization ever started while a body phase was still open, a flat parent
    would become a lie.
    """
    events = [
        event
        async for event in _BodyPhaseAgent(name="finalize_parent_agent").run(
            input="{}",
            stream=True,
            verbose=True,
            call_id="finalize_parent_call",
            conversation_id="conv_finalize_parent",
            persist_trace_phases=True,
        )
    ]

    body_end = next(event for event in _phase_events(events, "build_prompt_and_tools") if event.type == EventType.END)
    finalize_events = _phase_events(events, "finalize_execution")
    finalize_start = next(event for event in finalize_events if event.type == EventType.START)

    assert isinstance(body_end.timestamp, datetime)
    assert finalize_start.timestamp >= body_end.timestamp
    assert {event.parent_call_id for event in finalize_events} == {"finalize_parent_call"}
    assert _parent_phase_name(events, "finalize_execution") is None
