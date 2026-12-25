"""Characterization tests for the run-state steps ``Executable.run`` delegates to."""

from datetime import datetime, timezone

import pytest

from agentflow_core.exceptions import FrameworkError
from agentflow_core.execution.executable_run_steps import RunState, exception_error_fields, pop_run_options


def test_pop_run_options_removes_private_options_from_kwargs():
    started = datetime(2026, 1, 1, tzinfo=timezone.utc)
    kwargs = {"persist_trace_phases": True, "request_started_at": 1.5, "execution_started_at": started, "depth": 2}

    options = pop_run_options(kwargs)

    assert (options.persist_trace_phases, options.request_started_at, options.execution_started_at) == (
        True,
        1.5,
        started,
    )
    assert kwargs == {"depth": 2}


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"persist_trace_phases": 1}, "persist_trace_phases must be a boolean"),
        ({"request_started_at": 1}, "request_started_at must be a float"),
        ({"execution_started_at": "now"}, "execution_started_at must be a datetime"),
        ({"execution_started_at": datetime(2026, 1, 1)}, "execution_started_at must be timezone-aware"),  # noqa: DTZ001
    ],
)
def test_pop_run_options_rejects_malformed_options(kwargs, message):
    with pytest.raises(ValueError, match=message):
        pop_run_options(kwargs)


def _join(chunks):
    return "".join(chunks)


def test_text_segments_join_with_blank_line_and_discard_drops_open_segment():
    state = RunState(owns_registration=True)
    state.add_result_delta("first ")
    state.add_result_delta("turn")
    state.current_result_segment = None
    state.add_result_delta("abandoned")
    state.discard_open_segment()
    state.add_result_delta("second")
    state.full_reasoning_result.append("thought")

    state.aggregate_results(_join)

    assert state.final_result == "first turn\n\nsecond"
    assert state.final_reasoning_result == "thought"


def test_non_string_delta_aggregates_the_whole_result():
    state = RunState(owns_registration=False)
    state.add_result_delta("text")
    state.add_result_delta({"structured": True})

    state.aggregate_results(lambda chunks: list(chunks))

    assert state.final_result == ["text", {"structured": True}]
    assert state.final_reasoning_result is None


def test_record_error_event_reads_dict_and_scalar_content():
    state = RunState(owns_registration=False)
    state.record_error_event({"error_type": "ToolError", "message": "boom"})
    assert (state.success, state.execution_status, state.error_event_seen) == (False, "failed", True)
    assert (state.terminal_error_type, state.terminal_error_message) == ("ToolError", "boom")

    state = RunState(owns_registration=False)
    state.record_error_event(None)
    assert (state.terminal_error_type, state.terminal_error_message) == ("ExecutionError", "Execution failed")


def test_redacted_metric_error_only_for_failed_runs():
    state = RunState(owns_registration=False)
    state.mark_stopped("cancelled", "CancelledError", "Execution task was cancelled")
    assert state.redacted_metric_error() == (None, None)

    state.mark_stopped("failed", "", "")
    assert state.redacted_metric_error() == ("ExecutionError", None)


def test_exception_error_fields_prefers_explicit_then_framework_message():
    class Explicit(Exception):
        error_type = "Custom"
        error_message = "explicit"

    assert exception_error_fields(Explicit("ignored")) == ("Custom", "explicit")
    assert exception_error_fields(FrameworkError("raw cause")) == ("FrameworkError", "raw cause")
    assert exception_error_fields(RuntimeError("plain")) == ("RuntimeError", "plain")
