"""M3: ``Agent._do``'s ``finally`` must not block generator completion on
the final-metrics DB write.

The user has the full answer once the last content event is yielded; the
async generator (and thus the SSE connection / worker slot) must finish
without waiting for the best-effort ``ExecutionMetrics`` row to persist.
The metrics write is fired-and-forgotten and drained by the shutdown
lifespan, so it must still complete — just not on the response path.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from framework.agents._models import LLMCallOverrides, RuntimeContextInvariants, TurnState, _RunState
from framework.agents.agent import Agent, _build_latency_stage_summary_ms, _record_request_context_custom_metrics
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services.outbox_latency import record_outbox_enqueue_duration_metric
from framework.utils.async_tasks import drain_background_tasks

pytestmark = pytest.mark.unit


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

    await agent._log_final_metrics(context=context, run_state=run_state, duration_seconds=0.25)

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
    return _RunState(
        request_context=RuntimeContext(),
        response_chain=None,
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
async def test_slow_final_metrics_does_not_delay_generator_completion(monkeypatch):
    agent = Agent(name="MetricsAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    metrics_started = asyncio.Event()
    metrics_finished = asyncio.Event()
    release_metrics = asyncio.Event()

    async def slow_log_execution_metrics(**_kwargs):
        metrics_started.set()
        await release_metrics.wait()
        metrics_finished.set()

    async def fake_prepare_run(**_kwargs):
        return _minimal_run_state(execution_start=time.perf_counter() - 0.25)

    async def fake_run_turn_loop(*, context, run_state):  # noqa: ARG001
        yield Event.delta(call_id="call_1", content="final answer", root_call_id="call_1", seq=1)

    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.log_execution_metrics",
        slow_log_execution_metrics,
    )
    monkeypatch.setattr(agent, "_prepare_run", fake_prepare_run)
    monkeypatch.setattr(agent, "_run_turn_loop", fake_run_turn_loop)
    monkeypatch.setattr(agent, "_ensure_initialized", lambda: None)
    # Satisfy ``_do``'s early ``self.llm_service`` access without a real
    # service registry so the run reaches the turn loop + ``finally``.
    agent._llm_service = object()

    events: list[Event] = []
    gen = agent._do("hi", context)
    async for event in gen:
        events.append(event)
    # Generator is fully exhausted here (StopAsyncIteration delivered),
    # meaning ``_do``'s ``finally`` ran to completion.

    # The answer was delivered...
    assert any(e.content == "final answer" for e in events)
    # ...and the generator finished even though the metrics DB write is
    # still blocked mid-flight. If ``finally`` had awaited it, we would
    # have deadlocked above (release_metrics is never set before this).
    assert not metrics_finished.is_set()

    # The write was scheduled (fired-and-forgotten), not skipped.
    await asyncio.wait_for(metrics_started.wait(), timeout=1.0)

    # And the existing shutdown drain completes it — the task is tracked,
    # not leaked.
    release_metrics.set()
    await drain_background_tasks(timeout=2.0)
    assert metrics_finished.is_set()


@pytest.mark.asyncio
async def test_final_metrics_duration_is_captured_before_background_delay(monkeypatch):
    agent = Agent(name="MetricsAgentDelay")
    context = ExecutionContext(
        call_id="call_delay",
        root_call_id="call_delay",
        conversation_id="conv_delay",
        message_id="message_delay",
    )
    stored_coro = None
    durations: list[float] = []
    execution_start = time.perf_counter() - 0.1

    def hold_background_task(coro, **_kwargs):
        nonlocal stored_coro
        stored_coro = coro

    async def capture_log_execution_metrics(**kwargs):
        durations.append(kwargs["metrics"].duration)

    async def fake_prepare_run(**_kwargs):
        return _minimal_run_state(execution_start=execution_start)

    async def fake_run_turn_loop(*, context, run_state):  # noqa: ARG001
        yield Event.delta(call_id="call_delay", content="answer", root_call_id="call_delay", seq=1)

    monkeypatch.setattr("framework.agents.agent.fire_and_forget", hold_background_task)
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.log_execution_metrics",
        capture_log_execution_metrics,
    )
    monkeypatch.setattr(agent, "_prepare_run", fake_prepare_run)
    monkeypatch.setattr(agent, "_run_turn_loop", fake_run_turn_loop)
    monkeypatch.setattr(agent, "_ensure_initialized", lambda: None)
    agent._llm_service = object()

    async for _ in agent._do("hi", context):
        pass
    await asyncio.sleep(0.2)
    assert stored_coro is not None

    await stored_coro

    assert durations
    elapsed_after_delayed_background_await = time.perf_counter() - execution_start
    assert durations[0] < elapsed_after_delayed_background_await - 0.05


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

    # _do must not raise even though the metrics write blows up.
    async for _ in agent._do("hi", context):
        pass

    await drain_background_tasks(timeout=2.0)

    errors = context.get_custom_metrics().get("persistence_errors")
    assert errors == [
        {
            "op": "Agent._log_final_metrics",
            "error_type": "RuntimeError",
            "error_message": "db unavailable",
        }
    ]


@pytest.mark.asyncio
async def test_llmobs_close_is_emitted_as_trace_phase(monkeypatch):
    agent = Agent(name="MetricsAgentTrace")
    context = ExecutionContext(
        call_id="call_trace",
        root_call_id="call_trace",
        conversation_id="conv_trace",
        message_id="message_trace",
        persist_trace_phases=True,
    )
    close = Mock()
    record_trace_phase = AsyncMock()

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
    monkeypatch.setattr(
        "framework.agents.trace_phases.ExecutionService.record_trace_phase",
        record_trace_phase,
    )
    monkeypatch.setattr("framework.agents.agent.annotate_llmobs_span", lambda **_kwargs: None)
    monkeypatch.setattr(agent, "_prepare_run", fake_prepare_run)
    monkeypatch.setattr(agent, "_run_turn_loop", fake_run_turn_loop)
    monkeypatch.setattr(agent, "_ensure_initialized", lambda: None)
    agent._llm_service = object()

    events = [event async for event in agent._do("hi", context)]

    phase_events = [
        event
        for event in events
        if isinstance(event.content, dict) and event.content.get("name") == "close_agent_observability"
    ]
    answer_index = next(index for index, event in enumerate(events) if event.content == "answer")
    phase_start_index = events.index(phase_events[0])

    assert close.call_count == 1
    assert len(phase_events) == 1
    assert phase_events[0].type == EventType.START
    assert phase_start_index > answer_index
    assert any(
        event.type == EventType.END and isinstance(event.content, dict) and event.content.get("result") == {"turns": 1}
        for event in events
    )
    assert record_trace_phase.await_args.kwargs["phase_name"] == "close_agent_observability"
