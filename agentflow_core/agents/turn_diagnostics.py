"""Build trace phases and record timing and error details for an agent turn."""

import dataclasses
from datetime import datetime
import time
from typing import Any

from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.trace_phases import (
    TracePhase,
    is_trace_phase_event,
)
from agentflow_core.models.executable import (
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
)
from agentflow_core.observability.llmobs import mark_llmobs_span_error

_LLM_TRACE_DIAGNOSTICS_KEY = "_trace_diagnostics"
_PREPARE_MODEL_STREAM_DIAGNOSTIC = "prepare_model_stream"
_OPEN_PROVIDER_STREAM_DIAGNOSTIC = "open_provider_stream"
_STREAM_MODEL_RESPONSE_DIAGNOSTIC = "stream_model_response"


def _trace_diagnostic_section(response_metadata: dict[str, Any], section_name: str) -> dict[str, Any]:
    """One ``_diagnostic_span`` section, or ``{}`` when the LLM service recorded none."""
    return response_metadata.get(_LLM_TRACE_DIAGNOSTICS_KEY, {}).get(section_name, {})


def _trace_diagnostic_fields(response_metadata: dict[str, Any], section_name: str) -> dict[str, Any]:
    return _trace_diagnostic_section(response_metadata, section_name).get("fields", {})


def _stream_diagnostics_metadata(
    context: ExecutionContext,
    diagnostics: list[dict[str, Any]],
) -> EventMetadata:
    """Attach bounded LLM stream counters to a terminal error event."""
    metadata = context.metadata or EventMetadata(content_type="json")
    additional_data = dict(metadata.additional_data or {})
    additional_data["llm_stream_diagnostics"] = diagnostics
    return dataclasses.replace(metadata, additional_data=additional_data)


def _provider_call_started_at(response_metadata: dict[str, Any]) -> datetime | None:
    """When the provider call began, or ``None`` if preparation failed before reaching it.

    The open loop is sequential, so the first recorded span is the first attempt.
    """
    spans = _trace_diagnostic_section(response_metadata, _OPEN_PROVIDER_STREAM_DIAGNOSTIC).get("spans", [])
    return datetime.fromisoformat(spans[0]["started_at"]) if spans else None


def _parse_trace_diagnostic_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _build_diagnostic_detail_phase(
    context: ExecutionContext,
    *,
    parent_phase: TracePhase | None,
    span: dict[str, Any],
    names_by_span_id: dict[int, str],
) -> TracePhase | None:
    name = span.get("name")
    label = span.get("label")
    started_at = _parse_trace_diagnostic_datetime(span.get("started_at"))
    span_id = span.get("span_id")
    if (
        not isinstance(name, str)
        or not name
        or not isinstance(label, str)
        or not label
        or started_at is None
        or not isinstance(span_id, int)
        or isinstance(span_id, bool)
    ):
        return None

    container_call_id = context.call_id if parent_phase is None else parent_phase.call_id
    segment = "phase" if parent_phase is None else "detail"

    def _span_call_id(span_value: int, span_name: str) -> str:
        return f"{container_call_id}:{segment}:{span_value}:{span_name.replace(' ', '_')}"

    parent_span_id = span.get("parent_span_id")
    parent_call_id = container_call_id
    if isinstance(parent_span_id, int):
        parent_name = names_by_span_id.get(parent_span_id)
        if parent_name is not None:
            parent_call_id = _span_call_id(parent_span_id, parent_name)
    input_data = span.get("input")
    if not isinstance(input_data, dict):
        input_data = {}
    return TracePhase(
        call_id=_span_call_id(span_id, name),
        name=name,
        label=label,
        parent_call_id=parent_call_id,
        root_call_id=context.root_call_id,
        started_at=started_at,
        start_seq=context.next_seq(),
        input_data=input_data,
    )


def _diagnostic_detail_end_event(context: ExecutionContext, phase: TracePhase, span: dict[str, Any]) -> Event | None:
    completed_at = _parse_trace_diagnostic_datetime(span.get("completed_at"))
    if completed_at is None:
        return None
    return phase.end_event(
        context,
        result=span.get("result") if isinstance(span.get("result"), dict) else {},
        success=span.get("success") is not False,
        error_type=span.get("error_type") if isinstance(span.get("error_type"), str) else None,
        error_message=span.get("error_message") if isinstance(span.get("error_message"), str) else None,
        ended_at=completed_at,
    )


def _trace_diagnostic_phase_events(
    context: ExecutionContext,
    *,
    parent_phase: TracePhase | None,
    response_metadata: dict[str, Any],
    section_name: str,
) -> list[Event]:
    """Replay LLM-service diagnostic spans as trace phases.

    ``parent_phase`` nests them as detail rows under that phase; ``None`` emits
    them as top-level phases of the agent turn, peers of the phases the agent
    starts itself. Spans reach the list only through ``_finish_diagnostic_span``,
    so every field read below is present by construction.
    """
    spans = _trace_diagnostic_section(response_metadata, section_name).get("spans")
    if not isinstance(spans, list):
        return []

    # Spans nest — ``credential_capacity_reservation`` wraps ``credential_lookup``
    # — but they arrive as one flat list, and a span finishes after its children,
    # so a child appears earlier in the list than its parent. Resolving the call
    # id from ``span_id`` rather than from emission order is what lets a child
    # name a parent it has not reached yet.
    names_by_span_id = {
        item["span_id"]: item["name"]
        for item in spans
        if isinstance(item, dict) and isinstance(item.get("span_id"), int) and isinstance(item.get("name"), str)
    }

    events: list[Event] = []
    for item in spans:
        if not isinstance(item, dict):
            continue
        if _parse_trace_diagnostic_datetime(item.get("completed_at")) is None:
            continue
        phase = _build_diagnostic_detail_phase(
            context,
            parent_phase=parent_phase,
            span=item,
            names_by_span_id=names_by_span_id,
        )
        if phase is None:
            continue
        end_event = _diagnostic_detail_end_event(context, phase, item)
        if end_event is None:
            continue
        events.append(phase.start_event())
        events.append(end_event)
    return events


def _exception_error_fields(exc: BaseException) -> tuple[str, str]:
    """Error type and message for an exception, preferring the framework's own ``error_type``/``error_message``."""
    return (
        str(getattr(exc, "error_type", None) or type(exc).__name__),
        str(getattr(exc, "error_message", None) or str(exc)),
    )


def _mark_run_llmobs_error(run_state: Any, exc: BaseException) -> None:
    error_type, error_message = _exception_error_fields(exc)
    mark_llmobs_span_error(
        span=run_state.llmobs_handle.span if run_state.llmobs_handle is not None else None,
        error_type=error_type,
        error_message=error_message,
    )


def _record_trace_phase_duration_metric(context: ExecutionContext, event: Event) -> None:
    if event.type != EventType.END or not is_trace_phase_event(event) or not isinstance(event.content, dict):
        return
    phase_name = event.metadata.additional_data.get("phase_name") if event.metadata else None
    duration_seconds = event.content.get("duration")
    if not isinstance(phase_name, str) or not phase_name or not isinstance(duration_seconds, int | float):
        return
    durations = context.get_custom_metrics().get("agent_trace_phase_timings_ms", {})
    if not isinstance(durations, dict):
        durations = {}
    durations[phase_name] = round(max(0.0, float(duration_seconds)) * 1000.0, 1)
    context.add_custom_metric("agent_trace_phase_timings_ms", durations)


def _dispatch_trace_phase_completion(context: ExecutionContext, event: Event) -> None:
    """Record a completed trace phase's duration without writing it.

    Persistence belongs to the owning ``Executable.run`` boundary. Keeping
    this dispatcher metric-only prevents internal generator boundaries from
    duplicating or losing phase writes.
    """
    if event.type != EventType.END or not is_trace_phase_event(event):
        return
    _record_trace_phase_duration_metric(context, event)


def _record_first_llm_chunk_latency(
    context: ExecutionContext,
    *,
    first_chunk_seconds: float | None,
    stream_phase_started: float,
) -> float:
    if first_chunk_seconds is not None:
        return first_chunk_seconds
    now = time.perf_counter()
    first_chunk_seconds = now - stream_phase_started
    # User-perceived TTFT is the first LLM chunk for the whole run. Later model
    # turns keep their own trace phase durations, but must not overwrite this
    # value.
    if "first_llm_first_chunk_seconds" not in context.custom_metrics:
        context.add_custom_metric("first_llm_first_chunk_seconds", round(first_chunk_seconds, 3))
    # ``first_llm_first_chunk_seconds`` starts at the stream phase, so it omits
    # preflight, preparation, dispatch, and every pre-stream agent phase — the
    # span a user actually waits through. Measuring from request receipt closes
    # that gap in one number instead of leaving callers to sum stages that were
    # never designed to add up.
    if context.request_started_at is not None and "request_to_first_chunk_seconds" not in context.custom_metrics:
        context.add_custom_metric("request_to_first_chunk_seconds", round(now - context.request_started_at, 3))
    return first_chunk_seconds


def _record_request_context_custom_metrics(context: ExecutionContext, request_context: RuntimeContext) -> None:
    if request_context.agent_invocation_mode is not None:
        context.add_custom_metric("agent_invocation_mode", request_context.agent_invocation_mode.value)
    if request_context.context_blocks_injected:
        context.add_custom_metric("context_blocks_injected", request_context.context_blocks_injected)
    if request_context.preparation_timings_ms:
        context.add_custom_metric("chat_preparation_timings_ms", request_context.preparation_timings_ms)
    if request_context.latency_timings_ms:
        context.add_custom_metric("chat_latency_timings_ms", request_context.latency_timings_ms)


async def _complete_trace_phase(
    context: ExecutionContext,
    phase: TracePhase,
    *,
    result: dict[str, Any] | None = None,
    success: bool = True,
    exc: BaseException | None = None,
) -> Event:
    end_event = phase.end_event(
        context,
        result=result,
        success=success,
        error_type=type(exc).__name__ if exc else None,
        error_message=str(exc) if exc else None,
    )
    _record_trace_phase_duration_metric(context, end_event)
    return end_event


def _finish_reason_value(raw_finish_reason: Any) -> str | None:
    """Return a provider finish_reason token, treating empty strings as absent."""
    if raw_finish_reason is None:
        return None
    if isinstance(raw_finish_reason, str):
        return raw_finish_reason or None
    enum_value = getattr(raw_finish_reason, "value", None)
    if isinstance(enum_value, str):
        return enum_value or None
    raise TypeError("finish_reason must be a non-empty string, a string-valued enum, or None")
