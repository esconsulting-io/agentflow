"""Run state and observability steps for ``Executable.run``.

``Executable.run`` drives one execution: setup, the body stream, the failure and
cancellation paths, and finalization. The steps here hold the state that run
carries between those phases and the tracing, LLM-observability and metrics work
it does along the way. They depend on nothing in ``framework.models.executable``
at runtime, so that module can import them without a cycle.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import datetime
import time
from typing import TYPE_CHECKING, Any

from agentflow_core.cancellation import OperationCancelled
from agentflow_core.config import environment as envvars
from agentflow_core.context.trace_tags import build_llmobs_context_tags
from agentflow_core.exceptions import FrameworkError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution_contract import TERMINAL_DETAIL_KEYS, ExecutionType, terminal_outcome_from_metadata
from agentflow_core.observability import llmobs, tracing
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.llmobs import mark_llmobs_span_error
from agentflow_core.observability.metrics import MetricsClient
from agentflow_core.security.redaction import redact_text

if TYPE_CHECKING:
    from collections.abc import Callable

    from agentflow_core.agent_chat_error_classifier import AgentChatErrorClassification
    from agentflow_core.execution.trace_phases import TracePhase
    from agentflow_core.models.executable import ExecutionContext, ExecutionMetrics
    from agentflow_core.observability.llmobs import LLMObsSpanHandle

logger = get_logger()


@dataclass(frozen=True, slots=True)
class RunOptions:
    """Private ``run`` keyword options, validated and removed from the ``_do`` kwargs."""

    persist_trace_phases: bool
    request_started_at: float | None
    execution_started_at: datetime | None


def pop_run_options(kwargs: dict[str, Any]) -> RunOptions:
    """Pop and validate the options ``run`` consumes itself."""
    persist_trace_phases = kwargs.pop("persist_trace_phases", False)
    if type(persist_trace_phases) is not bool:
        raise ValueError("persist_trace_phases must be a boolean")
    request_started_at = kwargs.pop("request_started_at", None)
    if request_started_at is not None and type(request_started_at) is not float:
        raise ValueError("request_started_at must be a float perf_counter stamp or None")
    execution_started_at = kwargs.pop("execution_started_at", None)
    if execution_started_at is not None and not isinstance(execution_started_at, datetime):
        raise ValueError("execution_started_at must be a datetime or None")
    if execution_started_at is not None and execution_started_at.tzinfo is None:
        raise ValueError("execution_started_at must be timezone-aware")
    return RunOptions(persist_trace_phases, request_started_at, execution_started_at)


@dataclass
class RunState:
    """Everything one ``run`` call carries from its body to its terminal events."""

    owns_registration: bool
    setup_phase: TracePhase | None = None
    success: bool = True
    execution_status: str = "completed"
    final_result: Any = None
    final_reasoning_result: Any | None = None
    terminal_metrics: ExecutionMetrics | None = None
    terminal_error_type: str | None = None
    terminal_error_message: str | None = None
    terminal_outcome: str | None = None
    terminal_details: dict[str, Any] = field(default_factory=dict)
    terminal_execution_status: str | None = None
    error_counted: bool = False
    # Set when the body's own ERROR event ended the run; run returns without a terminal END.
    error_event_seen: bool = False
    finalization_started_at: datetime | None = None
    finalization_completed_at: datetime | None = None
    finalization_start_seq: int | None = None
    full_result: list[Any] = field(default_factory=list)
    full_result_segments: list[list[str]] = field(default_factory=list)
    current_result_segment: list[str] | None = None
    current_result_segment_start: int = 0
    saw_non_string_result_delta: bool = False
    full_reasoning_result: list[Any] = field(default_factory=list)

    def capture_terminal_outcome(self, event_additional_data: dict[str, Any]) -> None:
        """Adopt the terminal outcome contract one of this call's own events declares."""
        event_outcome, event_execution_status = terminal_outcome_from_metadata(event_additional_data)
        if event_outcome is not None:
            self.terminal_outcome = event_outcome
            self.terminal_execution_status = event_execution_status
            self.terminal_details = {
                key: event_additional_data[key] for key in TERMINAL_DETAIL_KEYS if key in event_additional_data
            }

    def record_error_event(self, content: Any) -> None:
        """End the run on this call's own ERROR event."""
        self.success = False
        self.execution_status = "failed"
        self.final_result = None
        self.error_counted = True
        self.error_event_seen = True
        if isinstance(content, dict):
            self.terminal_error_type = str(content.get("error_type") or "ExecutionError")
            self.terminal_error_message = str(content.get("error_message") or content.get("message") or content)
        else:
            self.terminal_error_type = "ExecutionError"
            self.terminal_error_message = str(content) if content is not None else "Execution failed"

    def mark_stopped(self, execution_status: str, error_type: str, error_message: str) -> None:
        """Record a run that ended without a result."""
        self.success = False
        self.execution_status = execution_status
        self.final_result = None
        self.terminal_error_type = error_type
        self.terminal_error_message = error_message

    def clear_result(self) -> None:
        """Drop the result text gathered so far (a guardrail blocked it)."""
        self.full_result.clear()
        self.full_result_segments.clear()
        self.current_result_segment = None
        self.saw_non_string_result_delta = False

    def add_result_delta(self, content: Any) -> None:
        """Append one result delta, extending the open text segment."""
        self.full_result.append(content)
        if isinstance(content, str):
            if self.current_result_segment is None:
                self.current_result_segment = []
                self.current_result_segment_start = len(self.full_result) - 1
                self.full_result_segments.append(self.current_result_segment)
            self.current_result_segment.append(content)
        else:
            self.saw_non_string_result_delta = True

    def discard_open_segment(self) -> None:
        """Retire the open text segment and the result deltas it holds."""
        if self.current_result_segment is None:
            return
        self.full_result_segments.pop()
        del self.full_result[self.current_result_segment_start :]
        self.current_result_segment = None

    def aggregate_results(self, aggregate: Callable[[list[Any]], Any]) -> None:
        """Assemble the final result and reasoning from the gathered deltas."""
        if self.full_result_segments and not self.saw_non_string_result_delta:
            segment_results = [aggregate(segment) for segment in self.full_result_segments]
            self.final_result = segment_results[0] if len(segment_results) == 1 else "\n\n".join(segment_results)
        elif self.full_result:
            self.final_result = aggregate(self.full_result)
        self.final_reasoning_result = aggregate(self.full_reasoning_result) if self.full_reasoning_result else None

    def redacted_metric_error(self) -> tuple[str | None, str | None]:
        """Return the error type and message a failed run records in its metrics row."""
        failed = self.execution_status == "failed"
        error_type = redact_text(self.terminal_error_type or "ExecutionError", max_chars=256) if failed else None
        error_message = redact_text(self.terminal_error_message) if failed and self.terminal_error_message else None
        return error_type, error_message


_SETUP_CANCELLATION_TYPES = (OperationCancelled, asyncio.CancelledError, GeneratorExit)


@dataclass
class RunTrace:
    """The APM span and root LLM-observability span one ``run`` call owns."""

    start_time: float
    span_tags: dict[str, Any] = field(default_factory=dict)
    trace_context: Any | None = None
    trace_span: Any | None = None
    llmobs_handle: LLMObsSpanHandle | None = None

    def start(
        self,
        context: ExecutionContext,
        *,
        input: Any,
        executable_name: str,
        role: ExecutionType,
        request_context: Any,
    ) -> None:
        """Open the execution span, and the LLM-observability span for a root call."""
        if request_context is not None and not isinstance(request_context, RuntimeContext):
            raise ValueError("request_context must be a RuntimeContext")
        self.span_tags = build_llmobs_context_tags(
            context,
            executable_name=executable_name,
            executable_role=role.value,
            request_context=request_context,
        )

        self.trace_context = tracing.start_span(
            f"{role.value}.execute",
            resource=executable_name,
            tags={
                "call_id": context.call_id,
                "parent_call_id": context.parent_call_id or "",
                "agent.name": executable_name,
                "agent.role": role.value,
                **self.span_tags,
            },
        )
        self.trace_span = self.trace_context.__enter__()

        if context.parent_call_id is None:
            llmobs_kind = "workflow" if role in (ExecutionType.AGENT, ExecutionType.SUB_AGENT) else "tool"
            self.llmobs_handle = llmobs.start_llmobs_span(
                llmobs_kind,
                name=executable_name,
                ml_app=envvars.DD_LLMOBS_ML_APP.get() or envvars.DD_SERVICE.get() or executable_name,
                session_id=context.conversation_id or context.root_call_id or context.call_id,
                input_data=input,
                tags=self.span_tags,
            )

    def close_trace_span(
        self, succeeded: bool, error_type: str | None = None, error_message: str | None = None
    ) -> None:
        """Annotate and close the execution span once; later calls do nothing."""
        if self.trace_span is None:
            return
        span, self.trace_span = self.trace_span, None
        try:
            if error_type:
                mark_llmobs_span_error(span=span, error_type=error_type, error_message=error_message)
                span.set_tag("error.msg", redact_text(error_message or ""))
            span.set_tag("success", succeeded)
            span.set_metric("duration_ms", (time.perf_counter() - self.start_time) * 1000)
        except Exception as exc:  # noqa: BLE001 — tag failures must not prevent span closure
            logger.warning(
                "Execution trace annotation failed",
                event="run.trace.annotation_failed",
                data={"error_type": type(exc).__name__},
                exc_info=True,
            )
        try:
            self.trace_context.__exit__(None, None, None)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001 — backend teardown must not block terminal events
            logger.warning(
                "Execution trace closure failed",
                event="run.trace.close_failed",
                data={"error_type": type(exc).__name__},
                exc_info=True,
            )

    def abort_setup(self, exc: BaseException) -> None:
        """Close both spans when setup fails before the body runs."""
        cancelled = isinstance(exc, _SETUP_CANCELLATION_TYPES)
        if not cancelled:
            mark_llmobs_span_error(
                span=self.llmobs_handle.span if self.llmobs_handle is not None else None,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
        if self.llmobs_handle is not None:
            self.llmobs_handle.close()
        self.close_trace_span(False, None if cancelled else type(exc).__name__, str(exc))

    def finish_llmobs(self, state: RunState, duration: float) -> None:
        """Annotate and close the root LLM-observability span with the run's outcome."""
        llmobs_handle = self.llmobs_handle
        if llmobs_handle is None:
            return
        execution_status = state.execution_status
        llmobs_status = (
            "waiting"
            if execution_status == "waiting"
            else "success"
            if state.success
            else "cancelled"
            if execution_status == "cancelled"
            else "error"
        )
        safe_terminal_error_type = (
            redact_text(state.terminal_error_type, max_chars=256)
            if execution_status == "failed" and state.terminal_error_type
            else None
        )
        safe_terminal_error_message = (
            redact_text(state.terminal_error_message)
            if execution_status == "failed" and state.terminal_error_message
            else None
        )
        llmobs_output = (
            state.final_result
            if state.success
            else {
                "status": llmobs_status,
                "error_type": safe_terminal_error_type,
                "error_message": safe_terminal_error_message,
                "result": state.final_result,
            }
        )
        if execution_status == "failed":
            mark_llmobs_span_error(
                span=llmobs_handle.span,
                error_type=state.terminal_error_type,
                error_message=state.terminal_error_message,
            )
        with contextlib.suppress(Exception):
            llmobs.annotate_llmobs_span(
                span=llmobs_handle.span,
                output_data=llmobs_output,
                metrics={"duration_ms": duration * 1000},
                tags={**self.span_tags, "status": llmobs_status},
            )
        with contextlib.suppress(Exception):
            llmobs_handle.close()


def record_execution_metrics(name: str, role: ExecutionType, state: RunState, duration: float) -> None:
    """Emit the execution duration, count and error metrics for one run."""
    try:
        _obs_metrics = MetricsClient.get()
        _obs_tags = [
            f"name:{name}",
            f"role:{role.value}",
            f"success:{str(state.success).lower()}",
            f"status:{state.execution_status}",
        ]
        _obs_metrics.histogram("execution.duration_seconds", duration, tags=_obs_tags)
        _obs_metrics.increment("execution.count", tags=_obs_tags)
        if state.execution_status == "failed":
            _obs_metrics.increment("execution.errors", tags=_obs_tags)
    except (ValueError, TypeError, RuntimeError):
        pass


def exception_error_fields(e: Exception) -> tuple[str, str]:
    """Return the terminal error type and message a body exception reports."""
    explicit_error_type = getattr(e, "error_type", None)
    explicit_error_message = getattr(e, "error_message", None)
    terminal_error_type = str(explicit_error_type) if explicit_error_type else type(e).__name__
    if explicit_error_message:
        terminal_error_message = str(explicit_error_message)
    elif isinstance(e, FrameworkError):
        # ``str(e)`` for a ToolError prepends "Type(Tool: x): "; the tool
        # identity and type are already structured fields, so surface the
        # raw cause as the message rather than a wrapper prefix.
        terminal_error_message = e.message
    else:
        terminal_error_message = str(e)
    return terminal_error_type, terminal_error_message


@dataclass(frozen=True, slots=True)
class FailureReport:
    """The redacted, classified view of a body exception that its ERROR event and marker carry."""

    safe_error_type: str
    safe_error_message: str
    structured_error_info: dict[str, Any]
    error_classification: AgentChatErrorClassification
