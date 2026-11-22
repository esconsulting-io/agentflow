"""M3: ``Agent._do``'s ``finally`` must not block generator completion on
the final-metrics DB write.

The user has the full answer once the last content event is yielded; the
async generator (and thus the SSE connection / worker slot) must finish
without waiting for the best-effort ``ExecutionMetrics`` row to persist.
The metrics write is fired-and-forgotten and drained by the shutdown
lifespan, so it must still complete — just not on the response path.
"""

import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from framework.agents._models import LLMCallOverrides, RuntimeContextInvariants, TurnState, _RunState
from framework.agents.agent import Agent, _build_latency_stage_summary_ms, _record_request_context_custom_metrics
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, EventMetadata, ExecutionContext
from framework.services.execution_contract import TERMINAL_OUTCOME_INCOMPLETE
from framework.services.outbox_latency import record_outbox_enqueue_duration_metric
from framework.utils.async_tasks import drain_background_tasks

pytestmark = pytest.mark.unit


class _NativeSpan:
    """Small span surface that preserves the native error snapshot at close."""

    def __init__(self) -> None:
        self.error = 0
        self.tags: dict[str, object] = {}

    def set_tags(self, tags: dict[str, object]) -> None:
        self.tags.update(tags)


def test_build_latency_stage_summary_combines_persisted_turn_stages():
    summary = _build_latency_stage_summary_ms(
        {
            "chat_preparation_timings_ms": {
                "endpoint_preflight": 42.25,
                "total": 100.0,
                "bad": "12",
            },
            "chat_latency_timings_ms": {
                "request_to_agent_run": 151.0,
                "prep_to_agent_run": 8.75,
            },
            "agent_trace_phase_timings_ms": {
                "prepare_request_context": 9.0,
                "stream_model_response": 123.44,
            },
            "outbox_enqueue_timings_ms": {
                "total": 3.21,
                "record_agent_text_segment": 2.2,
            },
            "first_llm_first_chunk_seconds": 0.456,
        }
    )

    assert summary == {
        "chat_preparation.endpoint_preflight": 42.2,
        "chat_preparation.total": 100.0,
        "chat_latency.request_to_agent_run": 151.0,
        "chat_latency.prep_to_agent_run": 8.8,
        "agent_trace.prepare_request_context": 9.0,
        "agent_trace.stream_model_response": 123.4,
        "outbox.enqueue.total": 3.2,
        "outbox.enqueue.record_agent_text_segment": 2.2,
        "user_perceived.first_llm_first_chunk": 456.0,
    }


def test_build_latency_stage_summary_keeps_stages_when_first_chunk_is_invalid():
    summary = _build_latency_stage_summary_ms(
        {
            "chat_preparation_timings_ms": {"endpoint_preflight": 42.25},
            "first_llm_first_chunk_seconds": "missing",
        }
    )

    assert summary == {"chat_preparation.endpoint_preflight": 42.2}


def test_outbox_enqueue_metric_records_after_enqueue_failure_path():
    context = ExecutionContext(call_id="call_outbox", root_call_id="call_outbox")

    record_outbox_enqueue_duration_metric(
        context,
        handler_name="handler_failed_before_row",
        started_at=time.perf_counter() - 0.001,
    )

    timings = context.get_custom_metrics()["outbox_enqueue_timings_ms"]
    assert timings["total"] >= 0.0
    assert timings["handler_failed_before_row"] >= 0.0


@pytest.mark.asyncio
async def test_log_final_metrics_persists_latency_stage_summary(monkeypatch):
    agent = Agent(name="MetricsAgentLatency")
    context = ExecutionContext(
        call_id="call_latency",
        root_call_id="call_latency",
        conversation_id="conv_latency",
        message_id="message_latency",
    )
    request_context = RuntimeContext(
        memory_enabled=True,
        preparation_timings_ms={
            "endpoint_preflight": 40.0,
            "total": 100.0,
        },
        latency_timings_ms={
            "request_to_agent_run": 150.0,
            "prep_to_agent_run": 10.0,
        },
    )
    _record_request_context_custom_metrics(context, request_context)
    captured_custom_metrics: list[dict[str, object]] = []

    async def capture_log_execution_metrics(**kwargs):
        captured_custom_metrics.append(dict(kwargs["metrics"].custom_metrics))

    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.log_execution_metrics",
        capture_log_execution_metrics,
    )
    run_state = _minimal_run_state()
    run_state.turn_state.completed = True

    await agent._log_final_metrics(
        context=context,
        run_state=run_state,
        duration_seconds=0.25,
        success=True,
        error_type=None,
        error_message=None,
    )

    assert captured_custom_metrics == [
        {
            "chat_preparation_timings_ms": {
                "endpoint_preflight": 40.0,
                "total": 100.0,
            },
            "chat_latency_timings_ms": {
                "request_to_agent_run": 150.0,
                "prep_to_agent_run": 10.0,
            },
            "latency_stages_ms": {
                "chat_preparation.endpoint_preflight": 40.0,
                "chat_preparation.total": 100.0,
                "chat_latency.request_to_agent_run": 150.0,
                "chat_latency.prep_to_agent_run": 10.0,
            },
        }
    ]


def _minimal_run_state(*, execution_start: float = 0.0) -> _RunState:
    """The only ``run_state`` fields ``_do``'s success path + ``finally``
    touch when the turn loop is stubbed: capabilities (planning gate +
    the ``not completed`` guard that lets the turn loop run),
    ``turn_state``, ``llmobs_handle`` (None → span close is a no-op), and
    ``execution_start`` (duration math). ``completed`` starts False so
    ``_do`` actually enters the (stubbed) turn loop."""

    async def _drain_persistence() -> None:
        return None

    return _RunState(
        request_context=RuntimeContext(memory_enabled=True),
        response_chain=SimpleNamespace(drain_persistence=_drain_persistence),  # type: ignore[arg-type]
        executor=None,
        params=LLMCallOverrides(),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=1,
        max_reflection_attempts=0,
        effective_reflection=False,
        original_user_content="hi",
        reflection_history=[],
        turn_state=TurnState(turn=0, completed=False),
        llmobs_handle=None,
        execution_start=execution_start,
    )


@pytest.mark.asyncio
async def test_do_publishes_a_finalizer_instead_of_writing_the_row(monkeypatch):
    """``_do`` must not write the row itself.

    It cannot: the terminal outcome (cancelled/failed, and the error that ended
    the run) is only known one frame out, in ``Executable.run``. When ``_do``
    wrote its own row anyway, every failed call persisted two rows. So ``_do``
    publishes a finalizer and writes nothing.
    """
    agent = Agent(name="MetricsAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    writes: list[dict] = []

    async def capture_log_execution_metrics(**kwargs):
        writes.append(kwargs)

    async def fake_prepare_run(**_kwargs):
        return _minimal_run_state(execution_start=time.perf_counter() - 0.25)

    async def fake_run_turn_loop(*, context, run_state):  # noqa: ARG001
        yield Event.delta(call_id="call_1", content="final answer", root_call_id="call_1", seq=1)

    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.log_execution_metrics",
        capture_log_execution_metrics,
    )
    monkeypatch.setattr(agent, "_prepare_run", fake_prepare_run)
    monkeypatch.setattr(agent, "_run_turn_loop", fake_run_turn_loop)
    monkeypatch.setattr(agent, "_ensure_initialized", lambda: None)
    # Satisfy ``_do``'s early ``self.llm_service`` access without a real
    # service registry so the run reaches the turn loop + ``finally``.
    agent._llm_service = object()

    events: list[Event] = []
    async for event in agent._do("hi", context):
        events.append(event)

    assert any(e.content == "final answer" for e in events)
    # Nothing written, and nothing left running that could write later.
    await drain_background_tasks(timeout=2.0)
    assert writes == []
    # The finalizer is published and ready for run() to invoke with the outcome.
    assert context.finalize_execution_metrics is not None

    await context.finalize_execution_metrics(success=True, error_type=None, error_message=None)
    assert len(writes) == 1
    assert writes[0]["metrics"].success is True


@pytest.mark.asyncio
async def test_final_metrics_duration_is_captured_before_background_write(monkeypatch):
    agent = Agent(name="MetricsAgentDelay")
    context = ExecutionContext(
        call_id="call_delay",
        root_call_id="call_delay",
        conversation_id="conv_delay",
        message_id="message_delay",
    )
    durations: list[float] = []
    execution_start = 10.0

    async def capture_log_execution_metrics(**kwargs):
        durations.append(kwargs["metrics"].duration)

    async def fake_prepare_run(**_kwargs):
        return _minimal_run_state(execution_start=execution_start)

    async def fake_run_turn_loop(*, context, run_state):  # noqa: ARG001
        yield Event.delta(call_id="call_delay", content="answer", root_call_id="call_delay", seq=1)

    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.log_execution_metrics",
        capture_log_execution_metrics,
    )
    monkeypatch.setattr(agent, "_prepare_run", fake_prepare_run)
    monkeypatch.setattr(agent, "_run_turn_loop", fake_run_turn_loop)
    monkeypatch.setattr(agent, "_ensure_initialized", lambda: None)
    monkeypatch.setattr("framework.agents.agent.time.perf_counter", lambda: 10.25)
    agent._llm_service = object()

    async for _ in agent._do("hi", context):
        pass

    assert context.finalize_execution_metrics is not None
    await context.finalize_execution_metrics(success=True, error_type=None, error_message=None)

    # The row is written later, off the response path. Its duration must be
    # the captured run duration, not a fresh clock read in the writer.
    assert durations == [0.25]


@pytest.mark.asyncio
async def test_final_metrics_failure_is_recorded_not_raised(monkeypatch):
    """A failing background metrics write must not surface out of ``_do``;
    ``_log_final_metrics`` catches the exception and records it on context
    custom metrics (``persistence_errors``) instead."""
    agent = Agent(name="MetricsAgent2")
    context = ExecutionContext(
        call_id="call_2",
        root_call_id="call_2",
        conversation_id="conv_2",
        message_id="message_2",
    )

    async def boom_log_execution_metrics(**_kwargs):
        raise RuntimeError("db unavailable")

    async def fake_prepare_run(**_kwargs):
        return _minimal_run_state()

    async def fake_run_turn_loop(*, context, run_state):  # noqa: ARG001
        yield Event.delta(call_id="call_2", content="answer", root_call_id="call_2", seq=1)

    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.log_execution_metrics",
        boom_log_execution_metrics,
    )
    monkeypatch.setattr(agent, "_prepare_run", fake_prepare_run)
    monkeypatch.setattr(agent, "_run_turn_loop", fake_run_turn_loop)
    monkeypatch.setattr(agent, "_ensure_initialized", lambda: None)
    agent._llm_service = object()

    async for _ in agent._do("hi", context):
        pass

    # The finalizer runs in a background task nobody awaits, so a DB failure
    # here has no caller to surface to — it must be recorded, not raised.
    assert context.finalize_execution_metrics is not None
    await context.finalize_execution_metrics(success=True, error_type=None, error_message=None)

    errors = context.get_custom_metrics().get("persistence_errors")
    assert errors == [
        {
            "op": "Agent._log_final_metrics",
            "error_type": "RuntimeError",
            "error_message": "db unavailable",
        }
    ]


@pytest.mark.asyncio
async def test_llmobs_span_closes_once_after_the_last_content_event(monkeypatch):
    """The agent-level LLMObs span is closed exactly once, in ``_do``'s
    ``finally``, and never before the last content event has been handed to
    the caller. It is a synchronous in-process close with no I/O, so it does
    not get its own trace phase — this test is the only thing that proves it
    still runs and still stays off the token path.
    """
    agent = Agent(name="MetricsAgentTrace")
    context = ExecutionContext(
        call_id="call_trace",
        root_call_id="call_trace",
        conversation_id="conv_trace",
        message_id="message_trace",
        persist_trace_phases=True,
    )
    close = Mock()

    async def fake_prepare_run(**_kwargs):
        run_state = _minimal_run_state(execution_start=time.perf_counter() - 0.1)
        run_state.llmobs_handle = SimpleNamespace(span=object(), close=close)
        run_state.turn_state.turn = 1
        return run_state

    async def fake_run_turn_loop(*, context, run_state):  # noqa: ARG001
        yield Event.delta(call_id="call_trace", content="answer", root_call_id="call_trace", seq=1)

    async def fast_log_execution_metrics(**_kwargs):
        return None

    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.log_execution_metrics",
        fast_log_execution_metrics,
    )
    monkeypatch.setattr("framework.agents.agent.annotate_llmobs_span", lambda **_kwargs: None)
    monkeypatch.setattr(agent, "_prepare_run", fake_prepare_run)
    monkeypatch.setattr(agent, "_run_turn_loop", fake_run_turn_loop)
    monkeypatch.setattr(agent, "_ensure_initialized", lambda: None)
    agent._llm_service = object()

    close_count_at_each_event: list[tuple[object, int]] = []
    async for event in agent._do("hi", context):
        close_count_at_each_event.append((event.content, close.call_count))

    # The answer reached the caller before the span was closed: closing is a
    # teardown step, not something the user's first/last token waits on.
    assert ("answer", 0) in close_count_at_each_event
    # ...and teardown actually ran, exactly once, by the time the generator
    # exhausted.
    assert close.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("close_at", ["initial_trace", "content", "finalize_turn_metrics", "close_llmobs_span"])
async def test_do_closes_native_span_when_generator_closes_during_finalization(monkeypatch, close_at):
    """Generator shutdown at every finalizer yield still closes the owned span."""
    agent = Agent(name="MetricsAgentEarlyClose")
    context = ExecutionContext(
        call_id=f"call_early_close_{close_at}",
        root_call_id=f"call_early_close_{close_at}",
        conversation_id=f"conv_early_close_{close_at}",
        message_id=f"message_early_close_{close_at}",
    )
    span = _NativeSpan()
    closed_snapshot: dict[str, object] = {}

    def close_span() -> None:
        closed_snapshot.update(error=span.error, tags=dict(span.tags))

    async def fake_prepare_run(**_kwargs):
        run_state = _minimal_run_state(execution_start=time.perf_counter() - 0.1)
        run_state.llmobs_handle = SimpleNamespace(span=span, close=close_span)
        if close_at == "initial_trace":
            run_state.trace_events = [Event.delta(call_id=context.call_id, content="trace", seq=1)]
        return run_state

    async def fake_run_turn_loop(*, context, run_state):  # noqa: ARG001
        yield Event.delta(call_id=context.call_id, content="answer", root_call_id=context.root_call_id, seq=2)

    monkeypatch.setattr(agent, "_prepare_run", fake_prepare_run)
    monkeypatch.setattr(agent, "_run_turn_loop", fake_run_turn_loop)
    monkeypatch.setattr(agent, "_ensure_initialized", lambda: None)
    monkeypatch.setattr("framework.agents.agent.annotate_llmobs_span", lambda **_kwargs: None)
    agent._llm_service = object()

    generator = agent._do("hi", context)
    while True:
        event = await anext(generator)
        phase_name = (event.metadata.additional_data or {}).get("phase_name") if event.metadata else None
        is_target = (
            close_at == "initial_trace"
            or phase_name == close_at
            or (close_at == "content" and event.content == "answer")
        )
        if is_target:
            await generator.aclose()
            break

    assert closed_snapshot == {"error": 0, "tags": {}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_error"),
    [
        ("own_failed_terminal", 1),
        ("own_failed_named_cancel", 1),
        ("nested_recovered_failure", 0),
        ("cancelled_error", 0),
    ],
)
async def test_do_marks_only_owned_non_cancelled_terminal_failures(monkeypatch, scenario, expected_error):
    """Agent LLMObs status follows the agent-owned terminal outcome boundary."""
    agent = Agent(name="MetricsAgentStatus")
    context = ExecutionContext(
        call_id=f"call_status_{scenario}",
        root_call_id=f"call_status_{scenario}",
        conversation_id=f"conv_status_{scenario}",
        message_id=f"message_status_{scenario}",
    )
    span = _NativeSpan()
    closed_snapshot: dict[str, object] = {}

    def close_span() -> None:
        closed_snapshot.update(error=span.error, tags=dict(span.tags))

    async def fake_prepare_run(**_kwargs):
        run_state = _minimal_run_state(execution_start=time.perf_counter() - 0.1)
        run_state.llmobs_handle = SimpleNamespace(span=span, close=close_span)
        return run_state

    async def fake_run_turn_loop(*, context, run_state):  # noqa: ARG001
        if scenario == "own_failed_named_cancel":
            yield Event.error(
                call_id=context.call_id,
                error_type="OperationCancelled",
                error_message="application failure",
                metadata=EventMetadata(content_type="json").with_terminal_outcome(
                    TERMINAL_OUTCOME_INCOMPLETE,
                    execution_status="failed",
                ),
            )
        elif scenario == "own_failed_terminal":
            result = {"terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE}
            yield Event.end(
                call_id=context.call_id,
                result=result,
                metadata=EventMetadata(content_type="json").with_terminal_outcome(
                    TERMINAL_OUTCOME_INCOMPLETE,
                    execution_status="failed",
                ),
            )
        elif scenario == "nested_recovered_failure":
            yield Event.error(
                call_id="nested-tool-call",
                error_type="ToolError",
                error_message="nested failure",
            )
            yield Event.delta(call_id=context.call_id, content="recovered")
        else:
            yield Event.error(
                call_id=context.call_id,
                error_type="OperationCancelled",
                error_message="Operation was cancelled",
            )

    monkeypatch.setattr(agent, "_prepare_run", fake_prepare_run)
    monkeypatch.setattr(agent, "_run_turn_loop", fake_run_turn_loop)
    monkeypatch.setattr(agent, "_ensure_initialized", lambda: None)
    monkeypatch.setattr("framework.agents.agent.annotate_llmobs_span", lambda **_kwargs: None)
    agent._llm_service = object()

    events = [event async for event in agent._do("hi", context)]

    assert events
    assert closed_snapshot["error"] == expected_error


def test_build_latency_stage_summary_surfaces_end_to_end_ttft():
    summary = _build_latency_stage_summary_ms(
        {
            "first_llm_first_chunk_seconds": 0.456,
            "request_to_first_chunk_seconds": 1.789,
        }
    )

    assert summary == {
        "user_perceived.first_llm_first_chunk": 456.0,
        "user_perceived.ttft_total": 1789.0,
    }


def test_build_latency_stage_summary_drops_invalid_end_to_end_ttft():
    """A bool is a contract violation, not a 1-second turn."""
    summary = _build_latency_stage_summary_ms(
        {
            "first_llm_first_chunk_seconds": 0.456,
            "request_to_first_chunk_seconds": True,
        }
    )

    assert summary == {"user_perceived.first_llm_first_chunk": 456.0}


def test_first_chunk_latency_records_span_from_request_receipt(monkeypatch):
    """TTFT must cover preflight/prep/dispatch, not just the stream window."""
    from framework.agents.agent import _record_first_llm_chunk_latency

    monkeypatch.setattr("framework.agents.agent.time.perf_counter", lambda: 2.0)
    context = ExecutionContext(
        call_id="call_ttft",
        root_call_id="call_ttft",
        request_started_at=0.0,
    )

    _record_first_llm_chunk_latency(
        context,
        first_chunk_seconds=None,
        stream_phase_started=1.5,
    )

    assert context.custom_metrics["first_llm_first_chunk_seconds"] == 0.5
    # The whole point: the end-to-end number is materially larger than the
    # stream-window number, because it includes everything before the open.
    assert context.custom_metrics["request_to_first_chunk_seconds"] == 2.0


def test_first_chunk_latency_skips_end_to_end_without_a_request_stamp(monkeypatch):
    """Sub-agents and workers have no user waiting; they must not emit TTFT."""
    from framework.agents.agent import _record_first_llm_chunk_latency

    monkeypatch.setattr("framework.agents.agent.time.perf_counter", lambda: 0.25)
    context = ExecutionContext(call_id="call_sub", root_call_id="call_sub")

    _record_first_llm_chunk_latency(
        context,
        first_chunk_seconds=None,
        stream_phase_started=0.0,
    )

    assert "first_llm_first_chunk_seconds" in context.custom_metrics
    assert "request_to_first_chunk_seconds" not in context.custom_metrics


def test_first_chunk_latency_keeps_the_first_turns_end_to_end_value(monkeypatch):
    """Later model turns must not overwrite the run's TTFT."""
    from framework.agents.agent import _record_first_llm_chunk_latency

    clock = iter((1.0, 2.0))
    monkeypatch.setattr("framework.agents.agent.time.perf_counter", lambda: next(clock))
    context = ExecutionContext(
        call_id="call_ttft",
        root_call_id="call_ttft",
        request_started_at=0.0,
    )

    _record_first_llm_chunk_latency(context, first_chunk_seconds=None, stream_phase_started=0.9)
    first_value = context.custom_metrics["request_to_first_chunk_seconds"]
    # A second model turn must not overwrite the first value.
    _record_first_llm_chunk_latency(context, first_chunk_seconds=None, stream_phase_started=1.9)

    assert context.custom_metrics["request_to_first_chunk_seconds"] == first_value


def test_first_chunk_seconds_is_not_overwritten_by_later_model_turns(monkeypatch):
    """A turn with tool calls opens several model streams. TTFT is the *first*
    one; letting a later stream overwrite it reports the last hop's latency as
    the user's wait. This is the same last-write-wins shape that silently
    corrupted ``agent_trace_phase_timings_ms``."""
    from framework.agents.agent import _record_first_llm_chunk_latency

    clock = iter((2.0, 0.01))
    monkeypatch.setattr("framework.agents.agent.time.perf_counter", lambda: next(clock))
    context = ExecutionContext(call_id="call_ttft", root_call_id="call_ttft")

    _record_first_llm_chunk_latency(
        context,
        first_chunk_seconds=None,
        stream_phase_started=0.0,
    )
    first = context.custom_metrics["first_llm_first_chunk_seconds"]
    assert first == 2.0

    # Second model turn of the same run, much faster.
    _record_first_llm_chunk_latency(
        context,
        first_chunk_seconds=None,
        stream_phase_started=1.99,
    )

    assert context.custom_metrics["first_llm_first_chunk_seconds"] == first
