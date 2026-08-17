"""TTFT: pre-first-token trace-phase persistence must be dispatched in the
background, not awaited on the event-stream critical path.

The ``prepare_model_stream`` / ``open_provider_stream`` phases end before the
first content delta is yielded, so awaiting their DB write inline gates the
first token on a sequential round-trip.
``_dispatch_trace_phase_completion`` fires the write through
``fire_and_forget`` instead. The write must still run (drained at shutdown),
must skip the high-frequency delta hot path, and must record failures on the
context rather than surface them.
"""

import asyncio

import pytest

from framework.agents.agent import _dispatch_trace_phase_completion
from framework.agents.trace_phases import TracePhase
from framework.models.executable import Event, ExecutionContext
from framework.utils.async_tasks import drain_background_tasks

pytestmark = pytest.mark.unit


def _end_phase_event(context: ExecutionContext) -> Event:
    phase = TracePhase.start(context, "open_provider_stream", "Prepare/open provider stream")
    return phase.end_event(context, result={"model": "x"})


@pytest.mark.asyncio
async def test_end_phase_persistence_is_backgrounded_not_inline(monkeypatch):
    context = ExecutionContext(
        call_id="c1",
        root_call_id="c1",
        conversation_id="conv1",
        message_id="m1",
        persist_trace_phases=True,
    )
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def slow_record_trace_phase(**_kwargs):
        started.set()
        await release.wait()
        finished.set()

    monkeypatch.setattr(
        "framework.agents.trace_phases.ExecutionService.record_trace_phase",
        slow_record_trace_phase,
    )

    # Dispatch returns immediately even though the DB write blocks mid-flight.
    # An inline await here would deadlock (release is never set before this).
    _dispatch_trace_phase_completion(context, _end_phase_event(context))
    assert not finished.is_set()

    # The write was scheduled (fired-and-forgotten), not skipped.
    await asyncio.wait_for(started.wait(), timeout=1.0)

    # The tracked task is drained at shutdown, not leaked.
    release.set()
    await drain_background_tasks(timeout=2.0)
    assert finished.is_set()


@pytest.mark.asyncio
async def test_gate_only_dispatches_end_phase_events():
    context = ExecutionContext(
        call_id="c2",
        root_call_id="c2",
        conversation_id="conv2",
        message_id="m2",
        persist_trace_phases=True,
    )
    dispatched: list[object] = []

    def _capture(coro, **_kwargs):
        dispatched.append(coro)
        coro.close()

    # A content delta (the per-token hot path) and a phase START are both
    # no-ops in ``persist_trace_phase_completion``; the gate must skip them
    # rather than spawn no-op tasks per token.
    delta = Event.delta(call_id="c2", content="hi", root_call_id="c2", seq=1)
    start = TracePhase.start(context, "open_provider_stream", "Prepare/open provider stream").start_event()

    with pytest.MonkeyPatch().context() as mp:
        mp.setattr("framework.agents.agent.fire_and_forget", _capture)
        _dispatch_trace_phase_completion(context, delta)
        _dispatch_trace_phase_completion(context, start)
        assert dispatched == []

        _dispatch_trace_phase_completion(context, _end_phase_event(context))
        assert len(dispatched) == 1


@pytest.mark.asyncio
async def test_dispatch_skips_when_trace_persistence_policy_disabled():
    context = ExecutionContext(call_id="c4", root_call_id="c4", conversation_id="conv4", message_id="m4")
    dispatched: list[object] = []

    def _capture(coro, **_kwargs):
        dispatched.append(coro)
        coro.close()

    with pytest.MonkeyPatch().context() as mp:
        mp.setattr("framework.agents.agent.fire_and_forget", _capture)
        _dispatch_trace_phase_completion(context, _end_phase_event(context))

    assert dispatched == []


@pytest.mark.asyncio
async def test_background_persistence_failure_is_recorded(monkeypatch):
    context = ExecutionContext(
        call_id="c3",
        root_call_id="c3",
        conversation_id="conv3",
        message_id="m3",
        persist_trace_phases=True,
    )

    async def boom_record_trace_phase(**_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(
        "framework.agents.trace_phases.ExecutionService.record_trace_phase",
        boom_record_trace_phase,
    )

    _dispatch_trace_phase_completion(context, _end_phase_event(context))
    await drain_background_tasks(timeout=2.0)

    errors = context.get_custom_metrics().get("persistence_errors")
    assert errors == [
        {
            "op": "Agent.persist trace phase",
            "error_type": "RuntimeError",
            "error_message": "db down",
        }
    ]


def test_dispatch_helper_is_synchronous():
    # The dispatcher must not be a coroutine — call sites invoke it without
    # ``await`` so the event stream never blocks on it.
    assert not asyncio.iscoroutinefunction(_dispatch_trace_phase_completion)
