"""Nesting for LiteLLM diagnostic spans.

Diagnostic spans nest in code — ``credential_capacity_reservation`` wraps
``credential_lookup`` — but they are collected in one flat list per section. Without a recorded parent every
span reported as a sibling of its own parent, so a reader summing them doubled
the cost: in a real profile credential work read as 807ms + 797ms of parallel
effort when it was 807ms total, the child accounting for 98.8% of the parent.
That is the same misreading that produced a wrong latency diagnosis in this
project once already.
"""

from datetime import datetime, timedelta, timezone

import pytest

from agentflow_core.agents.turn_diagnostics import _trace_diagnostic_phase_events
from agentflow_core.execution.trace_phases import TracePhase
from agentflow_core.llm import model_dispatch as llm
from agentflow_core.models.executable import ExecutionContext
from tests.fixtures.llm_clock import fake_llm_clock

SECTION = llm._OPEN_PROVIDER_STREAM_DIAGNOSTIC


@pytest.fixture(autouse=True)
def _clear_open_spans():
    token = llm._OPEN_DIAGNOSTIC_SPAN_IDS.set(())
    yield
    llm._OPEN_DIAGNOSTIC_SPAN_IDS.reset(token)


def _phase_events(metadata: dict) -> dict[str, tuple[str, str | None]]:
    """Return ``{phase_name: (call_id, parent_call_id)}`` for the emitted phases."""
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    parent_phase = TracePhase.start(context, "open_provider_stream", "Open provider stream")
    events = _trace_diagnostic_phase_events(
        context,
        parent_phase=parent_phase,
        response_metadata=metadata,
        section_name=SECTION,
    )
    starts = {}
    for event in events:
        if event.type.value != "start":
            continue
        starts[event.metadata.additional_data["phase_name"]] = (event.call_id, event.parent_call_id)
    starts["__parent__"] = (parent_phase.call_id, parent_phase.parent_call_id)
    return starts


def test_a_span_opened_inside_another_reports_as_its_child():
    """The exact production pair: capacity reservation wraps credential lookup."""
    metadata: dict = {}
    with (
        llm._diagnostic_span(metadata, SECTION, "credential_capacity_reservation", "Credential/capacity reservation"),
        llm._diagnostic_span(metadata, SECTION, "credential_lookup", "Credential lookup"),
    ):
        pass

    phases = _phase_events(metadata)
    outer_call_id = phases["credential_capacity_reservation"][0]

    assert phases["credential_lookup"][1] == outer_call_id
    # And the outer one still belongs to the container phase.
    assert phases["credential_capacity_reservation"][1] == phases["__parent__"][0]


def test_sibling_spans_are_not_nested_inside_each_other():
    """Two spans opened in sequence are peers, not a chain."""
    metadata: dict = {}
    with llm._diagnostic_span(metadata, SECTION, "rate_limit_reservation", "Rate-limit reservation"):
        pass
    with llm._diagnostic_span(metadata, SECTION, "http_client_setup", "HTTP client setup"):
        pass

    phases = _phase_events(metadata)
    container = phases["__parent__"][0]

    assert phases["rate_limit_reservation"][1] == container
    assert phases["http_client_setup"][1] == container


def test_a_failing_span_does_not_adopt_the_spans_recorded_after_it():
    """An exception must unwind the open-span stack."""
    metadata: dict = {}
    with (
        pytest.raises(RuntimeError, match="provider exploded"),
        llm._diagnostic_span(metadata, SECTION, "open_provider_stream", "Open provider stream"),
    ):
        raise RuntimeError("provider exploded")
    with llm._diagnostic_span(metadata, SECTION, "usage_cost_accounting", "Usage cost accounting"):
        pass

    phases = _phase_events(metadata)
    assert phases["usage_cost_accounting"][1] == phases["__parent__"][0]


def test_manually_finished_spans_detach_by_identity_not_stack_order():
    """Hand-managed spans do not close in the order they opened.

    ``open_provider_stream`` and ``first_chunk_wait`` are started together and
    finished at different points, so removal has to be by identity — a stack pop
    would detach whichever span happened to be on top.

    The finish order alone cannot show this, because a span captures its parent
    when it *starts* and the stack empties either way. It only becomes visible
    when a span opens while an out-of-order finish has left the wrong entry on
    top: ``rate_limit_counter`` below must belong to the span still open
    (``first_chunk_wait``), not to the one already finished.
    """
    metadata: dict = {}
    outer = llm._start_diagnostic_span(metadata, SECTION, "stream_model_response", "Stream model response")
    inner = llm._start_diagnostic_span(metadata, SECTION, "first_chunk_wait", "First chunk wait")
    # Outer finishes first, out of order, while inner is still open.
    llm._finish_diagnostic_span(outer)
    with llm._diagnostic_span(metadata, SECTION, "rate_limit_counter", "Rate-limit counter"):
        pass
    llm._finish_diagnostic_span(inner)
    with llm._diagnostic_span(metadata, SECTION, "usage_cost_accounting", "Usage cost accounting"):
        pass

    phases = _phase_events(metadata)
    assert phases["first_chunk_wait"][1] == phases["stream_model_response"][0]
    assert phases["rate_limit_counter"][1] == phases["first_chunk_wait"][0]
    # Both hand-managed spans are closed, so the last span is not their child.
    assert phases["usage_cost_accounting"][1] == phases["__parent__"][0]


def test_concurrent_llm_calls_do_not_capture_each_others_spans():
    """One process serves many turns; an open span must not leak across them."""
    import asyncio

    async def _record(metadata: dict, outer_name: str, inner_name: str) -> None:
        with llm._diagnostic_span(metadata, SECTION, outer_name, outer_name):
            await asyncio.sleep(0)
            with llm._diagnostic_span(metadata, SECTION, inner_name, inner_name):
                await asyncio.sleep(0)

    async def _run() -> tuple[dict, dict]:
        first: dict = {}
        second: dict = {}
        await asyncio.gather(
            asyncio.ensure_future(_record(first, "rate_limit_reservation", "rate_limit_counter")),
            asyncio.ensure_future(_record(second, "credential_capacity_reservation", "credential_lookup")),
        )
        return first, second

    first_metadata, second_metadata = asyncio.run(_run())

    first = _phase_events(first_metadata)
    second = _phase_events(second_metadata)
    assert first["rate_limit_counter"][1] == first["rate_limit_reservation"][0]
    assert second["credential_lookup"][1] == second["credential_capacity_reservation"][0]


def test_span_timestamps_and_results_survive_the_nesting_change():
    """Nesting must not disturb what the phase reports."""
    metadata: dict = {}
    with llm._diagnostic_span(
        metadata,
        SECTION,
        "credential_lookup",
        "Credential lookup",
        input_data={"model": "gpt-test"},
        result={"cache_hit": True},
    ):
        pass

    span = metadata[llm._TRACE_DIAGNOSTICS_KEY][SECTION]["spans"][0]
    assert span["result"] == {"cache_hit": True}
    assert span["input"] == {"model": "gpt-test"}
    assert span["success"] is True
    assert isinstance(span["duration_ms"], int)
    assert datetime.fromisoformat(span["completed_at"]) >= datetime.fromisoformat(span["started_at"])
    assert datetime.fromisoformat(span["started_at"]).tzinfo == timezone.utc


def test_the_whole_stream_contains_the_wait_for_its_first_chunk():
    """``provider_stream_duration`` is the parent, ``first_chunk_wait`` the child.

    These two overlap without nesting cleanly: the wait ends on the first chunk
    while the stream span runs until the iterator is drained and closed. Parent
    is decided by open order, so opening the wait first reports the whole stream
    as its child — which reads as the first-chunk wait covering work that
    happened long after it finished. Observed in a real trace as a 386ms wait
    apparently containing a 766ms stream.
    """
    metadata: dict = {}
    stream = llm._start_diagnostic_span(metadata, SECTION, "provider_stream_duration", "Provider stream duration")
    wait = llm._start_diagnostic_span(metadata, SECTION, "first_chunk_wait", "First chunk wait")
    # The wait closes on the first chunk; the stream keeps running to the end.
    llm._finish_diagnostic_span(wait, result={"chunk_received": True})
    llm._finish_diagnostic_span(stream, result={"provider_chunk_count": 9})

    phases = _phase_events(metadata)
    assert phases["first_chunk_wait"][1] == phases["provider_stream_duration"][0]
    assert phases["provider_stream_duration"][1] == phases["__parent__"][0]


def test_explicit_root_parent_does_not_inherit_open_span():
    metadata: dict = {}
    outer = llm._start_diagnostic_span(metadata, SECTION, "provider_stream_duration", "Provider stream duration")
    sibling = llm._start_diagnostic_span(
        metadata,
        SECTION,
        "stream_processing",
        "Process provider stream",
        parent_span_id=None,
    )

    assert outer is not None
    assert sibling is not None
    assert sibling["parent_span_id"] is None

    llm._finish_diagnostic_span(sibling)
    llm._finish_diagnostic_span(outer)


def test_a_backdated_span_measures_from_the_moment_it_names():
    """``stream_drain`` cannot be opened when its work starts.

    A chunk is not known to be the last one until the stream ends, so the span
    covering everything after it can only be created in hindsight. Backdating is
    what makes it measure the real gap rather than the instant it was recorded —
    without it the drain would always read as ~0ms and explain nothing.
    """
    metadata: dict = {}
    started = datetime.now(timezone.utc) - timedelta(milliseconds=625)

    with fake_llm_clock() as clock:
        span = llm._start_diagnostic_span(
            metadata,
            SECTION,
            "stream_drain",
            "Stream drain",
            started_at=started,
            started_perf=clock.now - 0.625,
        )
        llm._finish_diagnostic_span(span, result={"provider_chunk_count": 9})

    recorded = metadata[llm._TRACE_DIAGNOSTICS_KEY][SECTION]["spans"][0]
    assert recorded["started_at"] == started.isoformat()
    assert recorded["duration_ms"] == 625
