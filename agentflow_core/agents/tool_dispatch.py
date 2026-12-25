# pyright: reportOptionalMemberAccess=false, reportAttributeAccessIssue=false
"""Tool call batches, runner events, trace phases and terminal outcomes."""

import asyncio
from collections.abc import Callable, Iterator
import contextlib
import dataclasses
import json
import time
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ValidationError

from agentflow_core import stored_tool_results
from agentflow_core.agents.tool_progress_events import _synthetic_progress_event
from agentflow_core.artifacts.result_preview import get_full_tool_result, is_private_artifact_read_result
from agentflow_core.batch.job_store import public_async_job_status
from agentflow_core.cancellation import await_with_cancellation
from agentflow_core.citations.authority import tool_source_hint
from agentflow_core.citations.egress import CitationInvocation, expand_citation_arguments
from agentflow_core.citations.handles import CitationHandleContractError
from agentflow_core.citations.keys import CITATION_SOURCE_HINT_KEY
from agentflow_core.context.message_roles import MessageRole
from agentflow_core.context.tool_context import (
    get_runtime_resources,
    get_tools,
    set_runtime_resources,
    set_tools,
)
from agentflow_core.conversations.history_rebuilder import (
    REASONING_ARTIFACT_KEY,
    serialize_tool_call_arguments,
)
from agentflow_core.evals.tool_behavior import EvaluationToolMock
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.execution.approval_dispatch import ApprovalDispatchParked
from agentflow_core.execution.delegation_events import DelegationParked
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.trace_phases import TracePhase, queue_trace_phase_persistence
from agentflow_core.execution_contract import (
    CACHED_TOOL_RESULT_KEY,
    FILLED_ARGUMENTS_KEY,
    TERMINAL_OUTCOME_INCOMPLETE,
    TERMINAL_OUTCOME_USER_STOPPED,
    execution_status_for_terminal_outcome,
    request_part_type_for_kind,
    response_part_type_for_kind,
    terminal_outcome_from_metadata,
)
from agentflow_core.live_content import LIVE_STREAM_CONTENT_TYPES
from agentflow_core.mcp_result_view import mcp_result_images
from agentflow_core.model_requests.message_metadata import TOOL_IMAGE_BLOCKS_KEY
from agentflow_core.model_requests.message_seq import SEQ_KEY, message_seq
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.events import USER_INTERACTION_EVENT_TYPES, USER_INTERACTION_WAIT_TERMINAL_EVENTS
from agentflow_core.models.executable import (
    Event,
    EventType,
    ExecutionContext,
    ensure_owned_seq_capacity,
    is_reasoning_content_type,
)
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.llmobs import (
    mark_llmobs_span_error,
)
from agentflow_core.observability.usage_context import get_agent_id, get_agent_name, set_agent_id, set_agent_name
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.tool_arguments import (
    validate_pydantic_arguments_preserving_explicit_nulls,
)
from agentflow_core.tool_results.result_serialization import (
    completed_without_output_tool_result,
    validate_retrieval_source,
)
from agentflow_core.tools.result_serialization import (
    fit_kb_document_result_to_context_window,
    kb_document_context_budget_unavailable,
    tool_result_to_json_string,
)
from agentflow_core.tools.result_summarizers import cache_large_result

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from agentflow_core.agents.tool_executor import _ToolDispatch


logger = get_logger()


class ToolExecutionPersistenceError(RuntimeError):
    """Raised when a tool call's execution rows could not be recorded, so the turn fails instead of losing them."""

    def __init__(self, tool_call_id: str, operation: str) -> None:
        self.tool_call_id = tool_call_id
        self.operation = operation
        super().__init__(f"Tool call {tool_call_id!r} was not durably recorded ({operation}).")


class SubAgentSetupPersistenceError(RuntimeError):
    """Raised when a sub-agent cannot be durably recorded before dispatch."""

    def __init__(self, operations: list[str]) -> None:
        self.operations = operations
        operation_list = ", ".join(operations) or "sub-agent setup"
        super().__init__(
            "Sub-agent setup persistence failed "
            f"({operation_list}); delegated work was not started because it could not be durably recorded."
        )


def _is_live_stream_event(event: Event) -> bool:
    metadata = event.metadata
    if metadata is None:
        return False
    return metadata.content_type in LIVE_STREAM_CONTENT_TYPES


def _is_nested_reasoning_event(event: Event) -> bool:
    metadata = event.metadata
    if metadata is None or event.parent_call_id is None:
        return False
    return is_reasoning_content_type(metadata.content_type)


def _should_forward_runner_event(
    event: Event,
    *,
    context_verbose: bool,
    is_sub_agent: bool,
    is_user_interaction_event: bool,
) -> bool:
    if context_verbose or is_user_interaction_event or _is_live_stream_event(event):
        return True
    if event.type == EventType.ERROR and isinstance(event.content, dict):
        content = event.content
        error_info = content.get("error_info")
        details = error_info.get("details") if isinstance(error_info, dict) else content.get("details")
        if isinstance(details, dict) and isinstance(details.get("integration_action"), dict):
            return True
    return is_sub_agent and _is_nested_reasoning_event(event)


@contextlib.contextmanager
def _runner_agent_context(executable: Any) -> Iterator[None]:
    bind_agent_context = getattr(executable, "_bind_agent_context", None)
    if not callable(bind_agent_context):
        yield
        return

    previous_agent_id = get_agent_id()
    previous_agent_name = get_agent_name()
    previous_tools = get_tools()
    previous_runtime_resources = get_runtime_resources()
    bind_agent_context()
    try:
        yield
    finally:
        set_agent_id(previous_agent_id)
        set_agent_name(previous_agent_name)
        set_tools(previous_tools)
        set_runtime_resources(previous_runtime_resources)


def _should_persist_interaction_event(
    *,
    is_user_interaction_event: bool,
    is_sub_agent_dispatch: bool,
    event_call_id: str | None,
    dispatched_call_id: str | None,
    context: ExecutionContext,
) -> bool:
    """Whether this executor frame owns the durable user-interaction projection."""
    if not is_user_interaction_event or not context.conversation_id or not event_call_id:
        return False
    if context.verbose:
        return not is_sub_agent_dispatch or event_call_id == dispatched_call_id
    return context.parent_call_id is None


def _execution_kind_for_dispatch(is_sub_agent: bool) -> str:
    return "sub_agent" if is_sub_agent else "tool"


def _request_part_type_for_dispatch(is_sub_agent: bool) -> str:
    return request_part_type_for_kind(_execution_kind_for_dispatch(is_sub_agent))


def _response_part_type_for_dispatch(is_sub_agent: bool) -> str:
    return response_part_type_for_kind(_execution_kind_for_dispatch(is_sub_agent))


def _tool_result_retrieval_source_or_none(tool_call_id: str, result: dict[str, Any]) -> str | None:
    if "retrieval_source" not in result:
        return None
    retrieval_source = result["retrieval_source"]
    if not isinstance(retrieval_source, str):
        logger.warning(
            f"Tool result for call_id {tool_call_id!r} has non-string retrieval_source; skipping retrieval hint",
            event="tool_result.invalid_retrieval_source",
            data={"tool_call_id": tool_call_id},
        )
        return None
    try:
        return validate_retrieval_source(retrieval_source)
    except ValueError as exc:
        logger.warning(
            "Tool result has invalid retrieval_source; skipping retrieval hint",
            event="tool_result.invalid_retrieval_source",
            data={"tool_call_id": tool_call_id, "retrieval_source": retrieval_source, "error_type": type(exc).__name__},
        )
        return None


@dataclasses.dataclass(frozen=True)
class _DispatchDescriptor:
    """Start-event metadata and execution identifiers shared by both dispatch modes."""

    role: str
    job_id_prefix: str
    operation: str
    extra_additional_data: dict[str, Any] | None


@dataclasses.dataclass
class _ToolCallBatch:
    """Shared mutable state for one concurrent tool-call batch.

    One per ``ToolExecutor.execute()``; passed explicitly into each
    ``_run_single_tool`` task instead of closure-captured.

    The per-turn LLM-call snapshot (``params``, ``request_context``, and the
    turn reasoning anchors) is pinned here rather than on the executor:
    ``ToolExecutor.execute()`` runs once per tool turn
    but the executor instance lives for the whole ``_do()``. A tool task that
    fails to unwind within the post-abort gather would otherwise survive into
    the next turn and read the next turn's overrides off the executor. Pinning
    onto the batch — already threaded into every task — keeps each task reading
    its own turn's values.
    """

    context: ExecutionContext
    event_queue: "asyncio.Queue[Event | None]"
    tool_results: dict[str, dict[str, Any]]
    tool_request_part_seqs: dict[str, int]
    tool_response_part_seqs: dict[str, int]
    history_cutoff_seq: int
    completed_count: int
    expected_tools: int
    params: LLMCallOverrides
    request_context: RuntimeContext | None
    turn_reasoning_artifact: dict[str, Any] | None
    turn_reasoning_anchor_call_id: str | None
    citation_invocation: CitationInvocation | None = None
    assistant_tool_turn_index: int = 0
    trace_parent_call_id: str | None = None
    # The first execution-row write that failed in this batch. The batch raises it once every task has settled.
    persistence_error: ToolExecutionPersistenceError | None = None
    parked: DelegationParked | ApprovalDispatchParked | None = None
    turn_budget_checkpoint: dict[str, int | bool] | None = None
    # Children whose relationship to this agent was revoked or changed since the runtime was built.
    unavailable_sub_agent_ids: frozenset[str] = frozenset()
    # Published/consumed conversation rows that later model output must follow.
    observed_seqs: list[int] = dataclasses.field(default_factory=list)


async def _cache_tool_result(
    result: dict[str, Any],
    *,
    tool_name: str,
    tool_call_id: str,
    conversation_id: str | None,
    mode: str,
    context: ExecutionContext,
    event_queue: "asyncio.Queue[Event | None]",
    parent_call_id: str | None = None,
) -> tuple[dict[str, Any] | None, int]:
    cache_trace_phase = None
    if context.persist_trace_phases:
        cache_trace_phase = TracePhase.start(
            context,
            "result_cache",
            "Result Cache",
            input_data={"tool_name": tool_name, "mode": mode},
            parent_call_id=parent_call_id,
        )
        with contextlib.suppress(asyncio.QueueFull):
            event_queue.put_nowait(cache_trace_phase.start_event())

    cache_start = time.perf_counter()
    cache_phase_error: BaseException | None = None
    cached_summary = None
    try:
        cached_summary = await cache_large_result(
            result=result,
            tool_name=tool_name,
            conversation_id=conversation_id,
            tool_call_id=tool_call_id,
            mode=mode,
        )
    except Exception as exc:  # noqa: BLE001 — caching is an optimization, never the tool result
        cache_phase_error = exc
        runtime_events.log_tool_result_cache_failed(logger, tool_name, tool_call_id, str(exc), exc_info=True)
    except (asyncio.CancelledError, GeneratorExit) as exc:
        cache_phase_error = exc
        raise
    finally:
        if cache_trace_phase is not None:
            end_event = cache_trace_phase.end_event(
                context,
                result={
                    "tool_name": tool_name,
                    "cache_id": cached_summary.get("cache_id") if cached_summary else None,
                    "summary_completeness": (cached_summary.get("summary_completeness") if cached_summary else None),
                    "written": cached_summary is not None,
                },
                success=cache_phase_error is None,
                error_type=type(cache_phase_error).__name__ if cache_phase_error else None,
                error_message=str(cache_phase_error) if cache_phase_error else None,
            )
            with contextlib.suppress(asyncio.QueueFull):
                event_queue.put_nowait(end_event)
            queue_trace_phase_persistence(context, end_event)

    artifact_ids = stored_tool_results.tool_result_artifact_ids(result)
    if cached_summary is not None and artifact_ids is not None:
        cached_summary = {**cached_summary, "artifact_ids": artifact_ids}
    return cached_summary, int((time.perf_counter() - cache_start) * 1000)


@dataclasses.dataclass
class _RunnerConsumptionResult:
    final_result: Any = None
    terminal_part_seq: int | None = None
    terminal_event_seen: bool = False
    terminal_end_seen: bool = False
    terminal_error_seen: bool = False
    terminal_outcome: str | None = None
    terminal_error_forwarded: bool = False
    # The models the call's own LLM requests ran on, and the reasoning effort its last request carried.
    models_used: list[str] = dataclasses.field(default_factory=list)
    reasoning_effort: str | None = None


_TerminalToolDispatchKind = Literal["completed", "failed", "cancelled", "background_pending"]


@dataclasses.dataclass(frozen=True)
class _TerminalToolDispatchOutcome:
    """Canonical internal projections for one settled tool dispatch.

    The runner, approval workflow, background dispatcher, and exception paths
    retain ownership of how execution reaches a terminal point. This record
    owns the single interpretation of that point for the LLM, durable
    conversation part, observability, and response ordering.
    """

    kind: _TerminalToolDispatchKind
    llm_result: Any
    llm_success: bool
    persistence_output_data: dict[str, Any] | None
    persistence_error_info: dict[str, Any] | None
    persistence_status: str
    terminal_outcome: str | None
    terminal_part_seq: int | None
    artifact_private_result: bool = False

    @property
    def is_background_pending(self) -> bool:
        return self.kind == "background_pending"

    @property
    def progress_projection(self) -> tuple[str, str]:
        if self.kind == "cancelled":
            return "cancelled", "Stopped."
        if self.kind == "failed":
            return "failed", "Failed."
        return "completed", "Finished."

    def with_terminal_part_seq(self, terminal_part_seq: int) -> "_TerminalToolDispatchOutcome":
        return dataclasses.replace(self, terminal_part_seq=terminal_part_seq)

    def to_batch_tool_result(
        self,
        *,
        tool_name: str | None,
        retrieval_source: str,
        cached_summary: dict[str, Any] | None,
    ) -> dict[str, Any]:
        projection = {
            "tool_name": tool_name,
            "result": self.llm_result,
            "success": self.llm_success,
            "retrieval_source": retrieval_source,
        }
        if self.kind == "completed":
            projection["cached_summary"] = cached_summary
        return projection

    def replaced_by_persistence_failure(
        self,
        persistence_error: dict[str, Any],
    ) -> "_TerminalToolDispatchOutcome":
        return dataclasses.replace(
            self,
            kind="failed",
            llm_result=persistence_error,
            llm_success=False,
            persistence_output_data=dict(persistence_error),
            persistence_error_info={"error_message": persistence_error["error_message"]},
            persistence_status="failed",
            artifact_private_result=False,
            terminal_outcome=None,
        )


def _mark_failed_tool_llmobs_span(
    handle: Any | None,
    outcome: _TerminalToolDispatchOutcome,
) -> None:
    """Record a failed dispatch on its already-owned native LLMObs span."""
    if handle is None or outcome.kind != "failed":
        return
    result = outcome.llm_result
    error_info = outcome.persistence_error_info
    error_type = result.get("error_type") if isinstance(result, dict) else None
    if isinstance(error_info, dict):
        error_message = error_info.get("error_message")
    elif isinstance(result, dict):
        error_message = result.get("error_message")
    else:
        error_message = None
    mark_llmobs_span_error(
        span=handle.span,
        error_type=error_type,
        error_message=error_message,
    )


def _normalize_background_status(raw_status: Any) -> str:
    return public_async_job_status(raw_status, default="running")


def _interrupted_tool_result(outcome: str) -> dict[str, Any]:
    """The result of a call stopped by its cancellation token, carrying the token's real outcome."""
    status = execution_status_for_terminal_outcome(outcome)
    result: dict[str, Any] = {"cancelled": status == "cancelled", "status": status, "terminal_outcome": outcome}
    if status == "failed":
        result["error_type"] = "OperationIncomplete"
        result["error_message"] = "Execution stopped because its cancellation state could not be verified"
    return result


def _incomplete_tool_result(tool_name: str | None) -> dict[str, Any]:
    return {
        "error_message": f"Tool '{tool_name}' did not produce a result before the executor stopped waiting",
        "error_type": "ToolIncomplete",
        "terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE,
    }


def _terminal_error_result(content: Any, tool_name: str | None) -> Any:
    return content if content is not None else _incomplete_tool_result(tool_name)


def _tool_persistence_output_data(result: Any, *, is_sub_agent: bool) -> dict[str, Any] | None:
    persisted_result = stored_tool_results.sub_agent_result_for_parent(result) if is_sub_agent else result
    return stored_tool_results.tool_result_to_storage(persisted_result)


def _normalize_terminal_tool_dispatch_outcome(
    *,
    tool_name: str | None,
    result: Any,
    is_sub_agent: bool,
    terminal_event_seen: bool,
    terminal_end_seen: bool,
    terminal_error_seen: bool,
    terminal_outcome: str | None,
    terminal_part_seq: int | None,
) -> _TerminalToolDispatchOutcome:
    """Normalize existing execution signals into one closed dispatch outcome."""

    artifact_private_result = is_private_artifact_read_result(result)
    normalized_result = get_full_tool_result(result)
    normalized_outcome = terminal_outcome
    normalized_error_seen = terminal_error_seen
    if not terminal_event_seen and normalized_result is None:
        normalized_result = _incomplete_tool_result(tool_name)
        normalized_outcome = TERMINAL_OUTCOME_INCOMPLETE
        normalized_error_seen = True

    empty_output = terminal_end_seen and normalized_result is None
    if empty_output:
        normalized_result = completed_without_output_tool_result(tool_name)

    background_status = None
    if isinstance(normalized_result, dict) and normalized_result.get("mode") == "non_blocking":
        raw_background_status = normalized_result.get("status")
        if isinstance(raw_background_status, str):
            background_status = _normalize_background_status(raw_background_status)

    outcome_status = execution_status_for_terminal_outcome(normalized_outcome)
    explicitly_cancelled = (
        outcome_status == "cancelled"
        or (isinstance(normalized_result, dict) and normalized_result.get("cancelled") is True)
        or (
            normalized_error_seen
            and isinstance(normalized_result, dict)
            and normalized_result.get("error_type") == "OperationCancelled"
        )
        or background_status == "cancelled"
    )
    background_pending = background_status in {"queued", "running"}
    # Once admitted, the background job survives cancellation of the turn that returned its handle.
    if explicitly_cancelled:
        kind: _TerminalToolDispatchKind = "cancelled"
        normalized_outcome = normalized_outcome or TERMINAL_OUTCOME_USER_STOPPED
        if isinstance(normalized_result, dict) and normalized_result.get("cancelled") is not True:
            normalized_result = {**normalized_result, "cancelled": True}
    elif normalized_error_seen or outcome_status == "failed" or background_status == "failed":
        kind = "failed"
    elif background_pending:
        kind = "background_pending"
    else:
        kind = "completed"

    persistence_status = background_status if kind == "background_pending" and background_status else kind
    llm_success = kind != "failed"
    error_info = None
    if kind == "failed":
        error_message = (
            normalized_result.get("error_message") if isinstance(normalized_result, dict) else str(normalized_result)
        )
        error_info = {"error_message": error_message}

    return _TerminalToolDispatchOutcome(
        kind=kind,
        llm_result=normalized_result,
        llm_success=llm_success,
        persistence_output_data=_tool_persistence_output_data(normalized_result, is_sub_agent=is_sub_agent),
        persistence_error_info=error_info,
        persistence_status=persistence_status,
        terminal_outcome=normalized_outcome,
        terminal_part_seq=terminal_part_seq,
        artifact_private_result=artifact_private_result,
    )


async def _consume_runner_events(
    *,
    runner: Any,
    context: ExecutionContext,
    event_queue: "asyncio.Queue[Event | None]",
    tool_obj: Any,
    tool_name: str,
    tool_call_id: str,
    is_sub_agent: bool,
    display_metadata: dict[str, Any] | None,
    emit_synthetic_progress: bool,
    event_timeout: float | None,
    persist_foreground_interaction: Callable[[Event, ExecutionContext], None],
    tool_request_seq: int | None = None,
    runner_start_phase: TracePhase | None = None,
) -> _RunnerConsumptionResult:
    result = _RunnerConsumptionResult()
    runner_start_error: BaseException | None = None
    if emit_synthetic_progress:
        await event_queue.put(
            _synthetic_progress_event(
                context=context,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                phase="running",
                status=("Delegating..." if is_sub_agent else "Running..."),
                display_metadata=display_metadata,
            )
        )

    pending_runner_interactions: set[str] = set()
    runner_iter = runner.__aiter__()

    def _close_runner_start_phase(
        *,
        result: dict[str, Any],
        success: bool = True,
        error_type: str | None = None,
        error_message: str | None = None,
    ) -> None:
        nonlocal runner_start_phase
        if runner_start_phase is None:
            return
        end_event = runner_start_phase.end_event(
            context,
            result=result,
            success=success,
            error_type=error_type,
            error_message=error_message,
        )
        with contextlib.suppress(asyncio.QueueFull):
            event_queue.put_nowait(end_event)
        queue_trace_phase_persistence(context, end_event)
        runner_start_phase = None

    try:
        while True:
            try:
                runner_context = _runner_agent_context(tool_obj) if is_sub_agent else contextlib.nullcontext()
                next_event_timeout = None if pending_runner_interactions else event_timeout
                with runner_context:
                    event = await await_with_cancellation(
                        runner_iter.__anext__(),
                        cancellation_token=context.cancellation_token,
                        call_id=tool_call_id,
                        timeout=next_event_timeout,
                    )
            except StopAsyncIteration:
                _close_runner_start_phase(
                    result={"started": False},
                    success=False,
                    error_type="RunnerStoppedBeforeStart",
                    error_message="Runner stopped before emitting its first event",
                )
                break
            except asyncio.TimeoutError as exc:
                _close_runner_start_phase(
                    result={"started": False},
                    success=False,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )
                runtime_events.log_tool_event_timeout(logger, tool_name, tool_call_id, event_timeout)
                raise TimeoutError(
                    f"Tool '{tool_name}' timed out after {event_timeout}s without producing events"
                ) from None
            except (Exception, asyncio.CancelledError) as exc:
                _close_runner_start_phase(
                    result={"started": False},
                    success=False,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )
                raise

            await ensure_owned_seq_capacity(context)
            _close_runner_start_phase(result={"started": True})

            event_with_seq, forwarded_to_client = await _forward_runner_event(
                event=event,
                tool_call_id=tool_call_id,
                tool_request_seq=tool_request_seq,
                is_sub_agent=is_sub_agent,
                context=context,
                pending_runner_interactions=pending_runner_interactions,
                persist_foreground_interaction=persist_foreground_interaction,
                event_queue=event_queue,
            )

            if _record_runner_terminal(
                event_with_seq=event_with_seq,
                tool_call_id=tool_call_id,
                result=result,
                tool_name=tool_name,
                forwarded_to_client=forwarded_to_client,
            ):
                break
    except BaseException as exc:
        runner_start_error = exc
        raise
    finally:
        if runner_start_phase is not None:
            _close_runner_start_phase(
                result={"started": False},
                success=False,
                error_type=type(runner_start_error).__name__ if runner_start_error else "RunnerStoppedBeforeStart",
                error_message=(
                    str(runner_start_error) if runner_start_error else "Runner stopped before emitting its first event"
                ),
            )
        await _close_tool_runner(
            runner_iter=runner_iter,
            context=context,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            event_queue=event_queue,
        )

    return result


def _record_context_error(context: ExecutionContext, op: str, exc: BaseException) -> None:
    errors = context.get_custom_metrics().get("persistence_errors", [])
    if not isinstance(errors, list):
        errors = []
    errors.append(
        redact_value(
            {
                "op": op,
                "error_type": type(exc).__name__,
                "error_message": str(exc),
            }
        )
    )
    context.add_custom_metric("persistence_errors", errors)


def _exception_message(exc: BaseException) -> str:
    explicit_message = getattr(exc, "message", None)
    return str(explicit_message) if explicit_message else str(exc)


def _validate_sub_agent_modified_arguments(
    tool_obj: Any,
    tool_name: str,
    modified_arguments: dict[str, Any],
) -> dict[str, Any]:
    try:
        return validate_pydantic_arguments_preserving_explicit_nulls(
            tool_obj.args_schema, expand_citation_arguments(modified_arguments, None)
        )
    except (ValidationError, CitationHandleContractError) as exc:
        raise ToolExecutionError(
            message=redact_text(f"Approved argument changes for sub-agent '{tool_name}' are invalid: {exc}"),
            tool_name=tool_name,
            inputs=redact_value(modified_arguments),
            execution_id=f"approve_{tool_name}",
            is_retryable=False,
            error_type="APPROVAL_ARGUMENT_VALIDATION",
        ) from exc


def _tool_call_function_name(tool_call: dict[str, Any]) -> str | None:
    function = tool_call.get("function")
    name = function.get("name") if isinstance(function, dict) else None
    return name if isinstance(name, str) and name.strip() else None


def _is_well_formed_tool_call(tool_call: dict[str, Any]) -> bool:
    """A tool call the executor can run: non-empty string ``id`` AND ``function.name``.

    Mirrors the normalization in ``_run_single_tool`` (whitespace-only counts as
    missing) so the assistant message, the dispatch loop, and the appended tool
    result rows are all derived from the SAME set — a malformed call must never
    be advertised in the assistant message without a matching ``tool`` result.
    """
    raw_id = tool_call.get("id")
    return isinstance(raw_id, str) and bool(raw_id.strip()) and _tool_call_function_name(tool_call) is not None


def _with_replay_stable_arguments(
    tool_call: dict[str, Any],
    *,
    sub_agent_args_schema: type[BaseModel] | None,
) -> dict[str, Any]:
    """Return ``tool_call`` with its arguments rendered as history replay renders them.

    The assistant message appended here is resent on every later request of
    this run, and the next turn resends the same call rebuilt from persisted
    ``input_data``. Both must be the same bytes for the provider prompt cache to
    read this turn back. A sub-agent call persists its schema-validated
    arguments (defaults included), so pass that sub-agent's
    ``sub_agent_args_schema`` to render the same validated arguments here; plain
    tools persist the model's arguments as emitted and pass ``None``. Arguments
    that are not a JSON object, or that fail sub-agent validation, are left
    exactly as the model emitted them so dispatch reports the model's own input.
    """
    function = tool_call["function"]
    raw_arguments = function.get("arguments")
    if not isinstance(raw_arguments, str):
        return tool_call
    try:
        parsed_arguments = json.loads(raw_arguments)
    except json.JSONDecodeError:
        return tool_call
    if not isinstance(parsed_arguments, dict):
        return tool_call
    if sub_agent_args_schema is not None:
        try:
            parsed_arguments = validate_pydantic_arguments_preserving_explicit_nulls(
                sub_agent_args_schema, parsed_arguments
            )
        except ValidationError:
            return tool_call
    return {**tool_call, "function": {**function, "arguments": serialize_tool_call_arguments(parsed_arguments)}}


def _execution_timeout_seconds(tool_manager: Any, tool_name: str, tool_obj: Any, default_timeout: float) -> float:
    """Seconds a call to ``tool_name`` runs before the tool times it out.

    The agent assignment's ``execution_timeout`` is the budget the tool enforces when set; otherwise the
    tool's own ``timeout``, never below ``default_timeout``.
    """
    if tool_manager.has_execution_timeout_override(tool_name):
        return tool_manager.get_execution_timeout_override(tool_name)
    raw_timeout = getattr(tool_obj, "timeout", None)
    if raw_timeout is None:
        return default_timeout
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        return default_timeout
    return max(timeout, default_timeout)


@dataclasses.dataclass
class _DispatchChildSpan:
    """Handle for an open dispatch child phase.

    ``call_id`` is ``None`` when tracing is off, so a nested phase that parents
    to it falls back to the same "no tracing" branch instead of silently
    re-parenting to the agent call.
    """

    call_id: str | None
    result: dict[str, Any] = dataclasses.field(default_factory=dict)
    success: bool = True
    error_type: str | None = None
    error_message: str | None = None

    def fail(self, error_type: str, error_message: str) -> None:
        """Mark the phase failed for a failure that is recorded, not raised.

        ``_run_single_tool`` converts every tool failure into a result row
        instead of an exception, so without this a span would report success for
        a tool that errored and the trace would hide the turns worth reading.
        """
        self.success = False
        self.error_type = error_type
        self.error_message = error_message


@contextlib.asynccontextmanager
async def _dispatch_child_phase(
    *,
    context: ExecutionContext,
    parent_call_id: str | None,
    emit: Callable[[Event], None],
    name: str,
    label: str,
    input_data: dict[str, Any] | None = None,
) -> "AsyncIterator[_DispatchChildSpan]":
    """Record one trace phase nested under the ``dispatch_tool_calls`` phase.

    ``emit`` is deliberately synchronous: the phase closes inside a ``finally``
    that can run while a tool task is being cancelled, and an ``await`` there
    would introduce a new suspension point in the cancellation path. Callers
    pass either ``list.append`` (generator-side phases, drained by a later
    ``yield``) or a non-blocking ``Queue.put_nowait`` wrapper (task-side phases).

    A cancelled or failed body still closes the phase, marked failed — a span
    that only appears on success would hide exactly the turns worth explaining.
    """
    span = _DispatchChildSpan(call_id=None)
    if parent_call_id is None:
        yield span
        return
    phase = TracePhase.start(context, name, label, input_data=input_data, parent_call_id=parent_call_id)
    span.call_id = phase.call_id
    emit(phase.start_event())
    try:
        yield span
    except (Exception, asyncio.CancelledError, GeneratorExit) as exc:
        span.fail(type(exc).__name__, str(exc))
        raise
    finally:
        end_event = phase.end_event(
            context,
            result=span.result,
            success=span.success,
            error_type=span.error_type,
            error_message=span.error_message,
        )
        emit(end_event)
        queue_trace_phase_persistence(context, end_event)


def _tool_request_extra_metadata(
    batch: _ToolCallBatch,
    tool_call_id: str,
    saved_mock: EvaluationToolMock | None,
    filled_arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """Persist the call's mock identity, provider reasoning/signature provenance and framework-filled arguments.

    The request row's ``input_data`` stays what the model emitted, because it replays to the model as its own
    call; ``filled_arguments`` records the locked and default values the call ran with for people reading its
    input.
    """
    # The turn's reasoning artifact rides on its first tool_request row so
    # history rebuilds can re-attach it to the reconstructed assistant tool turn.
    request_extra_metadata: dict[str, Any] | None = (
        {"mocked": True, "tool_id": saved_mock.tool_id, "contract_hash": saved_mock.contract_hash}
        if saved_mock is not None
        else None
    )
    if batch.turn_reasoning_artifact is not None and tool_call_id == batch.turn_reasoning_anchor_call_id:
        request_extra_metadata = {
            **(request_extra_metadata or {}),
            REASONING_ARTIFACT_KEY: batch.turn_reasoning_artifact,
        }
    if filled_arguments:
        request_extra_metadata = {**(request_extra_metadata or {}), FILLED_ARGUMENTS_KEY: filled_arguments}
    return request_extra_metadata


def _validate_parked_tool_batch(parked, batch: _ToolCallBatch, tool_name: str | None) -> None:
    if batch.expected_tools != 1:
        raise RuntimeError("A durable wait cannot park a concurrent tool batch") from parked
    if isinstance(parked, DelegationParked) and (
        tool_name != "wait_for_event"
        or batch.request_context is None
        or batch.request_context.background_task_id != parked.task_id
    ):
        raise RuntimeError("Delegation park does not match the current native wait") from parked


async def _forward_runner_event(
    *,
    event: Event,
    tool_call_id: str,
    tool_request_seq: int | None,
    is_sub_agent: bool,
    context: ExecutionContext,
    pending_runner_interactions: set[str],
    persist_foreground_interaction: Callable[[Event, ExecutionContext], None],
    event_queue: "asyncio.Queue[Event | None]",
) -> tuple[Event, bool]:
    # Persisted children already own disjoint sequence blocks, including their
    # nested tools and interactions. Restamping here changes only the live stream,
    # leaving replay at the child's original positions.
    if event.type == EventType.START and event.call_id == tool_call_id and tool_request_seq is not None:
        event_with_seq = dataclasses.replace(event, seq=tool_request_seq)
    elif is_sub_agent and context.conversation_id:
        event_with_seq = event
    else:
        event_with_seq = dataclasses.replace(event, seq=context.next_seq())
    if event_with_seq.type == EventType.END and isinstance(event_with_seq.content, dict):
        stored_tool_results.tool_result_artifact_ids(event_with_seq.content.get("result"))

    is_user_interaction_event = event_with_seq.type in USER_INTERACTION_EVENT_TYPES
    if event_with_seq.starts_user_interaction_wait:
        pending_runner_interactions.add(event_with_seq.interaction_id)
    elif event_with_seq.type in USER_INTERACTION_WAIT_TERMINAL_EVENTS:
        pending_runner_interactions.discard(event_with_seq.interaction_id)

    # When verbose=False, nested user-interaction events (approvals, questions)
    # must still reach the client. Re-attach to the visible parent container.
    if is_user_interaction_event and not context.verbose:
        event_with_seq = dataclasses.replace(
            event_with_seq,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
        )

    if _should_persist_interaction_event(
        is_user_interaction_event=is_user_interaction_event,
        is_sub_agent_dispatch=is_sub_agent,
        event_call_id=event_with_seq.call_id,
        dispatched_call_id=tool_call_id,
        context=context,
    ):
        persist_foreground_interaction(event_with_seq, context)
    forwarded_to_client = _should_forward_runner_event(
        event_with_seq,
        context_verbose=context.verbose,
        is_sub_agent=is_sub_agent,
        is_user_interaction_event=is_user_interaction_event,
    )
    if forwarded_to_client:
        await event_queue.put(event_with_seq)
    return event_with_seq, forwarded_to_client


async def _close_tool_runner(
    *,
    runner_iter,
    context: ExecutionContext,
    tool_call_id: str,
    tool_name: str,
    event_queue: "asyncio.Queue[Event | None]",
) -> None:
    aclose = getattr(runner_iter, "aclose", None)
    if aclose is not None:
        runner_close_phase: TracePhase | None = None
        runner_close_error: BaseException | None = None
        if context.persist_trace_phases:
            runner_close_phase = TracePhase.start(
                context,
                "close_tool_runner",
                "Close tool runner",
                parent_call_id=tool_call_id,
                input_data={"tool_name": tool_name, "tool_call_id": tool_call_id},
            )
            with contextlib.suppress(asyncio.QueueFull):
                event_queue.put_nowait(runner_close_phase.start_event())
        try:
            await aclose()
        except Exception as exc:  # noqa: BLE001 — runner cleanup remains best-effort
            # Preserve the existing best-effort close behavior, but expose
            # the failure in the trace instead of reporting a false success.
            logger.warning("Tool runner close failed", event="tool.runner_close_failed", exc_info=True)
            runner_close_error = exc
        except BaseException as exc:
            runner_close_error = exc
            raise
        finally:
            if runner_close_phase is not None:
                end_event = runner_close_phase.end_event(
                    context,
                    result={"closed": runner_close_error is None},
                    success=runner_close_error is None,
                    error_type=type(runner_close_error).__name__ if runner_close_error else None,
                    error_message=str(runner_close_error) if runner_close_error else None,
                )
                with contextlib.suppress(asyncio.QueueFull):
                    event_queue.put_nowait(end_event)
                queue_trace_phase_persistence(context, end_event)


def _record_runner_terminal(
    *,
    event_with_seq: Event,
    tool_call_id: str,
    result: _RunnerConsumptionResult,
    tool_name: str,
    forwarded_to_client: bool,
) -> bool:
    # Only the runner's own terminal event defines this tool's result; nested
    # child terminals flow through but must not overwrite it.
    if (
        event_with_seq.type == EventType.END
        and isinstance(event_with_seq.content, dict)
        and event_with_seq.call_id == tool_call_id
    ):
        result.final_result = event_with_seq.content.get("result")
        result.terminal_part_seq = event_with_seq.seq
        result.terminal_event_seen = True
        result.terminal_end_seen = True
        # Only the outcome is recorded; downstream derives the status
        # from it. The helper still rejects a mismatched
        # outcome/status pair before the terminal is trusted.
        result.terminal_outcome, _ = terminal_outcome_from_metadata(
            event_with_seq.metadata.additional_data if event_with_seq.metadata is not None else None
        )
        result.models_used = list(event_with_seq.content.get("models_used") or [])
        result.reasoning_effort = (event_with_seq.content.get("custom_metrics") or {}).get("primary_reasoning_effort")
        return True
    elif event_with_seq.type == EventType.ERROR and event_with_seq.call_id == tool_call_id:
        result.final_result = _terminal_error_result(event_with_seq.content, tool_name)
        result.terminal_part_seq = event_with_seq.seq
        result.terminal_event_seen = True
        result.terminal_error_seen = True
        result.terminal_error_forwarded = forwarded_to_client
        return True
    return False


async def rebuild_tool_history(dispatch: "_ToolDispatch", history_rebuild_phase_events: list[Event]) -> None:
    async with _dispatch_child_phase(
        context=dispatch.context,
        parent_call_id=dispatch.trace_parent_call_id,
        emit=history_rebuild_phase_events.append,
        name="rebuild_tool_result_history",
        label="Rebuild tool-result history",
        input_data={"tool_call_count": len(dispatch.tool_calls)},
    ) as history_rebuild_span:
        # Update conversation history with tool results
        def _tool_history_seq(tool_call_id: str) -> int | None:
            if tool_call_id in dispatch.batch.tool_response_part_seqs:
                return dispatch.batch.tool_response_part_seqs[tool_call_id]
            return dispatch.batch.tool_request_part_seqs.get(tool_call_id)

        def _sort_key(call: dict[str, Any]) -> tuple[int, str]:
            cid = call["id"]
            seq = _tool_history_seq(cid)
            return (seq if seq is not None else 0, cid)

        # ``tool_calls`` is the filtered well-formed set: every entry has a
        # non-empty string ``id``, so each appended ``tool`` result row matches
        # a ``tool_calls`` entry on the assistant message built above.
        for tool_call in sorted(dispatch.tool_calls, key=_sort_key):
            tool_call_id = tool_call["id"]
            result = dispatch.batch.tool_results.get(tool_call_id)
            if result:
                llm_result = result["result"]
                tool_name = result.get("tool_name")
                cached = result.get("cached_summary")
                retrieval_source = _tool_result_retrieval_source_or_none(tool_call_id, result)
                # Live retrieval intentionally does not wait for the async outbox
                # apply. The response write is already durably queued; if the next
                # model round-trip wins the race, get_cached_result raises the
                # documented retryable ToolResultNotReady error.
                history_result = cached if cached is not None else llm_result
                if retrieval_source == _response_part_type_for_dispatch(True):
                    history_result = stored_tool_results.sub_agent_result_for_parent(history_result)
                active_model = dispatch.batch.params.model or dispatch.context.active_model
                is_success = result["success"]
                is_kb_document_result = tool_name == "read_kb_document" and is_success
                if is_kb_document_result and isinstance(history_result, str) and active_model:
                    try:
                        request_messages = list(dispatch.context.conversation_history)
                        request_messages.extend(dispatch.system_messages or [])
                        request_messages.extend(dispatch.runtime_context_messages or [])
                        if dispatch.tools:
                            request_messages.append(
                                {
                                    "role": MessageRole.SYSTEM,
                                    "content": json.dumps(dispatch.tools, ensure_ascii=False),
                                }
                            )
                        occupied_context_tokens = await dispatch.executor.memory_manager.count_history_tokens(
                            request_messages, model=active_model
                        )
                    except Exception as exc:  # noqa: BLE001 - return a compact error instead of unmeasured source text
                        logger.warning(
                            f"KB document context budget unavailable ({type(exc).__name__})",
                            event="tool.kb_context.budget_unavailable",
                            data={"error_type": type(exc).__name__},
                            exc_info=True,
                        )
                        history_result = kb_document_context_budget_unavailable()
                    else:
                        history_result = await asyncio.to_thread(
                            fit_kb_document_result_to_context_window,
                            history_result,
                            model=active_model,
                            occupied_context_tokens=occupied_context_tokens,
                            response_reserve_tokens=dispatch.response_reserve_tokens,
                        )
                content_for_history = tool_result_to_json_string(
                    history_result,
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    error_result=not result.get("success", True),
                    retrieval_source=retrieval_source,
                    retrieval_view="summary" if cached is not None else "result",
                )
                history_message: dict[str, Any] = {
                    "role": MessageRole.TOOL,
                    "tool_call_id": tool_call_id,
                    "name": result["tool_name"],
                    "content": content_for_history,
                }

                image_blocks = (
                    mcp_result_images(
                        result.get("result"), tool_call_id=tool_call_id, tool_name=result.get("tool_name")
                    )
                    if result.get("success", True)
                    else []
                )
                if image_blocks:
                    history_message[TOOL_IMAGE_BLOCKS_KEY] = image_blocks
                if isinstance(cached, dict) and cached:
                    history_message[CACHED_TOOL_RESULT_KEY] = cached
                if result.get("success", True) and dispatch.context.conversation_id:
                    citation_source = tool_source_hint(
                        result.get("result"),
                        tool_name=tool_name,
                        conversation_id=dispatch.context.conversation_id,
                        source_call_id=tool_call_id,
                    )
                    if citation_source is not None:
                        history_message[CITATION_SOURCE_HINT_KEY] = citation_source
                dispatch.executor._append_history_message(
                    dispatch.context,
                    history_message,
                    seq=_tool_history_seq(tool_call_id),
                )

        # The assistant tool-call turn was appended before any tool ran, so its
        # source seq (the earliest persisted tool_request row) is only known
        # now. Stamp it on the message itself when it lacks one.
        if (
            dispatch.batch.tool_request_part_seqs
            and 0 <= dispatch.assistant_tool_turn_index < len(dispatch.context.conversation_history)
            and message_seq(dispatch.context.conversation_history[dispatch.assistant_tool_turn_index]) is None
        ):
            dispatch.context.conversation_history[dispatch.assistant_tool_turn_index] = {
                **dispatch.context.conversation_history[dispatch.assistant_tool_turn_index],
                SEQ_KEY: min(dispatch.batch.tool_request_part_seqs.values()),
            }

        history_rebuild_span.result["tool_result_count"] = len(dispatch.batch.tool_results)
