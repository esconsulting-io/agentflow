import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.trace_phases import (
    TracePhase,
    TracePhaseRecorder,
    _trace_phase_event_sort_key,
    completed_phase_events,
    persist_trace_phase_completion,
)
from framework.models.executable import Event, EventType, ExecutionContext

pytestmark = pytest.mark.unit


def test_completed_phase_events_rejects_bool_start_seq():
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")

    events = completed_phase_events(
        context,
        name="text_output",
        label="Text output",
        started_at=datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc),
        ended_at=datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc),
        start_seq=True,  # type: ignore[arg-type]
    )

    assert events == []


def test_trace_phase_start_rejects_non_object_input_data():
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")

    with pytest.raises(ValueError, match="input_data must be a JSON object"):
        TracePhase.start(
            context,
            "build_prompt",
            "Build prompt",
            input_data=[],  # type: ignore[arg-type]
        )


def test_trace_phase_end_rejects_non_object_result():
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    phase = TracePhase.start(context, "build_prompt", "Build prompt")

    with pytest.raises(ValueError, match="result must be a JSON object"):
        phase.end_event(
            context,
            result=[],  # type: ignore[arg-type]
        )


def test_trace_phase_recorder_can_nest_pre_stream_phases():
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    recorder = TracePhaseRecorder(context)

    with (
        recorder.capture("parent_phase", "Parent phase") as parent_phase,
        recorder.capture("child_phase", "Child phase", parent_call_id=parent_phase.call_id),
    ):
        pass

    child_events = [event for event in recorder.events if event.metadata.additional_data["phase_name"] == "child_phase"]
    assert child_events
    assert {event.parent_call_id for event in child_events} == {parent_phase.call_id}


def test_trace_phase_recorder_marks_cancelled_capture_failed():
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    recorder = TracePhaseRecorder(context)

    with pytest.raises(asyncio.CancelledError), recorder.capture("prepare", "Prepare"):
        raise asyncio.CancelledError()

    end_event = recorder.events[-1]
    assert end_event.type.value == "end"
    assert end_event.content["success"] is False
    assert end_event.content["error_type"] == "CancelledError"


def test_trace_phase_event_sort_key_orders_missing_seq_by_timestamp():
    later = Event(
        type=EventType.END,
        call_id="later",
        timestamp=datetime(2026, 4, 26, 12, 0, 2, tzinfo=timezone.utc),
        seq=None,
    )
    earlier = Event(
        type=EventType.END,
        call_id="earlier",
        timestamp=datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc),
        seq=None,
    )

    assert sorted([later, earlier], key=_trace_phase_event_sort_key) == [earlier, later]


def test_trace_phase_event_sort_key_accepts_int_subclasses_but_not_bool():
    class Seq(int):
        pass

    seq_event = Event(type=EventType.END, call_id="seq", seq=Seq(2))
    bool_event = Event(type=EventType.END, call_id="bool", seq=True)  # type: ignore[arg-type]

    assert _trace_phase_event_sort_key(seq_event)[0] == 2
    assert _trace_phase_event_sort_key(bool_event)[0] == 2**31 - 1


@pytest.mark.asyncio
async def test_persist_trace_phase_completion_skips_malformed_event_payload():
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        persist_trace_phases=True,
    )
    phase = TracePhase.start(context, "build_prompt", "Build prompt")
    event = phase.end_event(context, result={"message_count": 1})
    event.content["input"] = []  # type: ignore[index]

    record_trace_phase = AsyncMock()
    with patch("framework.agents.trace_phases.ExecutionService.record_trace_phase", record_trace_phase):
        await persist_trace_phase_completion(context, event)

    record_trace_phase.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_trace_phase_completion_skips_missing_phase_name():
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        persist_trace_phases=True,
    )
    phase = TracePhase.start(context, "build_prompt", "Build prompt")
    event = phase.end_event(context, result={"message_count": 1})
    event.metadata.additional_data.pop("phase_name")

    record_trace_phase = AsyncMock()
    with patch("framework.agents.trace_phases.ExecutionService.record_trace_phase", record_trace_phase):
        await persist_trace_phase_completion(context, event)

    record_trace_phase.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_trace_phase_completion_skips_when_policy_disabled():
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    phase = TracePhase.start(context, "build_prompt", "Build prompt")
    event = phase.end_event(context, result={"message_count": 1})

    record_trace_phase = AsyncMock()
    with patch("framework.agents.trace_phases.ExecutionService.record_trace_phase", record_trace_phase):
        await persist_trace_phase_completion(context, event)

    record_trace_phase.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_trace_phase_completion_writes_when_policy_enabled():
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        persist_trace_phases=True,
    )
    phase = TracePhase.start(context, "build_prompt", "Build prompt")
    event = phase.end_event(context, result={"message_count": 1})

    record_trace_phase = AsyncMock()
    with patch("framework.agents.trace_phases.ExecutionService.record_trace_phase", record_trace_phase):
        await persist_trace_phase_completion(context, event)

    assert record_trace_phase.await_args.kwargs["phase_name"] == "build_prompt"
