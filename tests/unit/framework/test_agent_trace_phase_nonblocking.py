"""Trace phase writes stay off the execution stream and finish before teardown."""

import asyncio

import pytest

from framework.agents.trace_phases import TracePhase, queue_trace_phase_persistence
from framework.models.executable import Event, ExecutionContext
from framework.utils.async_tasks import drain_background_tasks

pytestmark = pytest.mark.unit


def _end_phase_event(context: ExecutionContext) -> Event:
    phase = TracePhase.start(context, "open_provider_stream", "Prepare/open provider stream")
    return phase.end_event(context, result={"model": "x"})


@pytest.mark.asyncio
async def test_trace_phase_write_is_queued_and_drained(monkeypatch):
    context = ExecutionContext(
        call_id="c1",
        root_call_id="c1",
        conversation_id="conv1",
        message_id="m1",
        persist_trace_phases=True,
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_record_trace_phase(**_kwargs):
        started.set()
        await release.wait()

    monkeypatch.setattr(
        "framework.agents.trace_phases.ExecutionService.record_trace_phase",
        slow_record_trace_phase,
    )

    end_event = _end_phase_event(context)
    task = queue_trace_phase_persistence(context, end_event)
    assert task is not None
    assert queue_trace_phase_persistence(context, end_event) is None
    assert len(context.trace_phase_persistence_tasks) == 1
    assert not task.done()

    await asyncio.wait_for(started.wait(), timeout=1.0)
    release.set()
    await drain_background_tasks(timeout=2.0)
    assert task.done()
    assert not task.cancelled()


def test_trace_phase_queue_ignores_non_terminal_events():
    context = ExecutionContext(
        call_id="c2",
        root_call_id="c2",
        conversation_id="conv2",
        persist_trace_phases=True,
    )
    phase = TracePhase.start(context, "open_provider_stream", "Prepare/open provider stream")

    assert queue_trace_phase_persistence(context, phase.start_event()) is None
    assert queue_trace_phase_persistence(context, Event.delta(call_id="c2", content="hi", seq=1)) is None
    assert context.trace_phase_persistence_tasks == []
