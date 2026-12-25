import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.execution.trace_phases import (
    TracePhase,
    TracePhaseRecorder,
    _trace_phase_event_sort_key,
    completed_phase_events,
    persist_trace_phase_completion,
)
from agentflow_core.models.executable import Event, EventType, ExecutionContext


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


def test_trace_phase_recorder_lets_an_explicit_parent_override_the_enclosing_phase():
    """``parent_call_id=`` names a parent the ``with`` nesting cannot express.

    The memory manager records phases under the phase it was handed, from
    inside a call the enclosing block does not lexically contain. The explicit
    argument must therefore beat the open-phase stack — asserted here by
    nesting inside ``outer_phase`` while claiming ``adopted_parent``.
    """
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    recorder = TracePhaseRecorder(context)
    adopted_parent = TracePhase.start(context, "adopted_parent", "Adopted parent")

    with (
        recorder.capture("outer_phase", "Outer phase") as outer_phase,
        recorder.capture("child_phase", "Child phase", parent_call_id=adopted_parent.call_id),
    ):
        pass

    child_events = [event for event in recorder.events if event.metadata.additional_data["phase_name"] == "child_phase"]
    assert child_events
    assert {event.parent_call_id for event in child_events} == {adopted_parent.call_id}
    assert outer_phase.call_id not in {event.parent_call_id for event in child_events}


@pytest.mark.parametrize("exception_type", [asyncio.CancelledError, GeneratorExit])
def test_trace_phase_recorder_marks_aborted_capture_failed(exception_type):
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    recorder = TracePhaseRecorder(context)

    with pytest.raises(exception_type), recorder.capture("prepare", "Prepare"):
        raise exception_type()

    end_event = recorder.events[-1]
    assert end_event.type.value == "end"
    assert end_event.content["success"] is False
    assert end_event.content["error_type"] == exception_type.__name__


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
    with patch("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase):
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
    with patch("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase):
        await persist_trace_phase_completion(context, event)

    record_trace_phase.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_trace_phase_completion_skips_when_policy_disabled():
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    phase = TracePhase.start(context, "build_prompt", "Build prompt")
    event = phase.end_event(context, result={"message_count": 1})

    record_trace_phase = AsyncMock()
    with patch("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase):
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
    with patch("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase):
        await persist_trace_phase_completion(context, event)

    assert record_trace_phase.await_args.kwargs["phase_name"] == "build_prompt"


def _phase_parent_call_ids(recorder: TracePhaseRecorder, phase_name: str) -> set[str | None]:
    return {
        event.parent_call_id for event in recorder.events if event.metadata.additional_data["phase_name"] == phase_name
    }


def test_trace_phase_recorder_nests_phases_entered_inside_another_phase():
    """A phase opened inside another phase's block is its child, not its peer."""
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    recorder = TracePhaseRecorder(context)

    with (
        recorder.capture("parent_phase", "Parent phase") as parent_phase,
        recorder.capture("child_phase", "Child phase"),
    ):
        pass

    assert _phase_parent_call_ids(recorder, "parent_phase") == {"call_1"}
    assert _phase_parent_call_ids(recorder, "child_phase") == {parent_phase.call_id}


def test_trace_phase_recorder_pops_a_closed_phase_before_its_next_sibling_opens():
    """The second child belongs to the enclosing phase, not to the first child."""
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    recorder = TracePhaseRecorder(context)

    with recorder.capture("outer_phase", "Outer phase") as outer_phase:
        with recorder.capture("first_child", "First child") as first_child:
            pass
        with recorder.capture("second_child", "Second child"):
            pass

    assert _phase_parent_call_ids(recorder, "second_child") == {outer_phase.call_id}
    assert first_child.call_id not in _phase_parent_call_ids(recorder, "second_child")


def test_trace_phase_recorder_unwinds_the_stack_when_a_phase_raises():
    """A failed phase must not adopt the phases recorded after it."""
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    recorder = TracePhaseRecorder(context)

    with recorder.capture("outer_phase", "Outer phase") as outer_phase:
        with pytest.raises(RuntimeError, match="phase failed"), recorder.capture("failing_phase", "Failing phase"):
            raise RuntimeError("phase failed")
        with recorder.capture("later_phase", "Later phase"):
            pass

    assert _phase_parent_call_ids(recorder, "later_phase") == {outer_phase.call_id}


async def test_trace_phase_recorder_parents_concurrent_siblings_to_the_enclosing_phase():
    """Interleaved phases are siblings under the phase that spawned them.

    ``_build_run_state`` loads the response chain and manages memory as two
    concurrent tasks. Each must see the open-phase stack as it stood when the
    task was created, so a shared mutable stack would make whichever task runs
    second a child of the one still open.
    """
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    recorder = TracePhaseRecorder(context)

    async def _record(name: str) -> None:
        with recorder.capture(name, name.replace("_", " ").capitalize()):
            # Yield so the sibling task opens its phase while this one is open.
            await asyncio.sleep(0)

    with recorder.capture("enclosing_phase", "Enclosing phase") as enclosing_phase:
        await asyncio.gather(
            asyncio.ensure_future(_record("first_sibling")),
            asyncio.ensure_future(_record("second_sibling")),
        )

    assert _phase_parent_call_ids(recorder, "first_sibling") == {enclosing_phase.call_id}
    assert _phase_parent_call_ids(recorder, "second_sibling") == {enclosing_phase.call_id}
