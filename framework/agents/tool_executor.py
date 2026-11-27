# pyright: reportOptionalMemberAccess=false, reportAttributeAccessIssue=false
"""ToolExecutor — concurrent tool execution + event streaming for Agent."""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
import contextlib
import dataclasses
from datetime import datetime
import json
import os
import time
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, ValidationError

from framework.agents._models import LLMCallOverrides, resolve_sub_agent_tool_overrides
from framework.agents.conversation_memory import HistoryBudgetExceeded
from framework.agents.history_rebuilder import (
    REASONING_PROVENANCE_KEY,
    get_sub_agent_scoped_history_cached,
    serialize_tool_call_arguments,
)
from framework.agents.hydration_retention import evict_tool_results_for_compaction
from framework.agents.message_seq import SEQ_KEY, message_seq
from framework.agents.trace_phases import TracePhase, TracePhaseRecorder, queue_trace_phase_persistence
from framework.batch.job_store import (
    SUB_AGENT_ASYNC_JOB_ID_PREFIX,
    TOOL_ASYNC_JOB_ID_PREFIX,
    JobMetadata,
    async_job_id,
    create_job,
    get_status,
    public_async_job_status,
)
from framework.cancellation import OperationCancelled, await_with_cancellation, cancelled_outcome
from framework.citations.authority import response_source_hint, tool_source_hint
from framework.citations.egress import CitationInvocation, expand_citation_arguments
from framework.citations.handles import CitationHandleContractError
from framework.citations.keys import CITATION_SOURCE_HINT_KEY
from framework.context.tool_context import (
    apply_tool_approval_policy,
    bind_client_capabilities_from_request_context,
    bind_resource_scopes_from_request_context,
    bind_tool_approval_policies_from_request_context,
    ensure_request_cache,
    get_agent_id,
    get_agent_name,
    get_auth_principal,
    get_runtime_resources,
    get_tenant_id,
    get_tool_approval_policy,
    get_tools,
    get_user_id,
    set_agent_id,
    set_agent_name,
    set_runtime_resources,
    set_tools,
)
from framework.database.connection import get_database
from framework.evals.dispatcher import require_eval_environment_tool_available
from framework.evals.reference import eval_environment_now
from framework.evals.tool_behavior import EvaluationToolMock
from framework.exceptions import ToolExecutionError, ToolNotFoundError
from framework.execution.delegation_events import DelegationParked
from framework.execution.runtime_context import RuntimeContext
from framework.llm.model_registry import normalize_supported_model_id
from framework.logging.enhanced_logger import get_logger
from framework.memory.auto_recall import (
    auto_recall_archival_memory,
    auto_recall_conversations,
)
from framework.memory.recall import (
    build_archival_recall_items,
    build_archival_recall_metadata,
)
from framework.models.enums import CACHED_TOOL_RESULT_KEY, ExecutionType, MessageRole
from framework.models.executable import (
    USER_INTERACTION_EVENT_TYPES,
    USER_INTERACTION_WAIT_TERMINAL_EVENTS,
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
    adopt_owned_seq_block,
    is_reasoning_content_type,
    progress_delta_event,
    reserve_owned_seq_block,
)
from framework.models.memory_policy import effective_memory_policy
from framework.observability.llmobs import (
    annotate_llmobs_span,
    build_llmobs_context_tags,
    mark_llmobs_span_error,
    resolve_ml_app,
    sanitize_llmobs_value,
    start_llmobs_span,
)
from framework.prompts.system_context import named_context_block
from framework.security.redaction import redact_text, redact_value
from framework.services.agent_relationship_authority_service import (
    InactiveSubAgentRelationshipError,
    require_active_sub_agent_relationships,
)
from framework.services.agent_tool_assignment_service import require_active_agent_tools
from framework.services.conversation_root_turn_service import check_current_root_turn
from framework.services.executable_approval import (
    approval_terminal_event_from_event,
    handle_executable_approval_workflow,
)
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
    TERMINAL_OUTCOME_INCOMPLETE,
    TERMINAL_OUTCOME_USER_STOPPED,
    build_execution_part_id,
    execution_status_for_terminal_outcome,
    request_part_type_for_kind,
    response_part_type_for_kind,
    terminal_outcome_from_metadata,
)
from framework.services.execution_guard import execution_guard, execution_start_guard
from framework.services.execution_service import ExecutionService
from framework.services.internal_service_credentials import get_internal_api_token
from framework.services.outbox_handlers import HANDLER_COMPLETE_EXECUTION_PART
from framework.services.outbox_latency import record_outbox_enqueue_duration_metric
from framework.services.outbox_service import enqueue_outbox
from framework.tools.argument_locks import FILLED_ARGUMENTS_KEY, framework_filled_arguments
from framework.tools.auth import require_tool_runtime_policy
from framework.tools.clean_validation import (
    parse_tool_input_to_args,
    validate_pydantic_arguments_preserving_explicit_nulls,
)
from framework.tools.progress import LIVE_STREAM_CONTENT_TYPES, TOOL_PROGRESS_CONTENT_TYPE, ToolProgress
from framework.tools.result_bounding import tool_result_budget_tokens
from framework.tools.result_serialization import (
    completed_without_output_tool_result,
    fit_kb_document_result_to_context_window,
    kb_document_context_budget_unavailable,
    sub_agent_result_for_parent,
    tool_result_artifact_ids,
    tool_result_storage_metadata,
    tool_result_to_json_string,
    tool_result_to_storage,
    validate_retrieval_source,
)
from framework.tools.result_summarizers import cache_large_result, dataset_declaration
from framework.tools.retired import retired_tool_error
from framework.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from framework.tools.tool import (
    TOOL_RUNTIME_VISIBILITY_DIRECT_ONLY,
    get_full_tool_result,
    is_private_artifact_read_result,
)
from framework.utils.async_tasks import fire_and_forget
from framework.utils.datetime_utils import utc_now_aware, utc_now_naive
from framework.utils.db_session import session_scope

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from framework.agents.conversation_memory import ConversationMemoryManager
    from framework.tools.tool_manager import ToolManager

logger = get_logger()

_DELEGATED_MEMORY_RECALL_TIMEOUT_SEC = 5.0

MAX_SUB_AGENT_DEPTH = 4
MAX_FAILED_TOOL_CALL_RESULTS = 1000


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


async def _apply_delegated_agent_memory(
    child_context: RuntimeContext,
    *,
    sub_agent: Any,
    query: str,
    user_id: str,
    conversation_id: str | None,
) -> None:
    # Parent recall belongs to the parent execution. A delegated agent starts
    # from its own policy and query, just as it would in a direct chat.
    child_context.set_archival_recall_items([])
    memory_policy = effective_memory_policy(
        sub_agent.config.memory_policy,
        None,
        get_auth_principal(),
        memory_enabled=child_context.memory_enabled,
    )
    child_context.set_memory_policy(memory_policy)
    agent_id = sub_agent._db_agent_id
    archival_task = (
        asyncio.create_task(
            auto_recall_archival_memory(
                memory_policy=memory_policy,
                user_id=user_id,
                message=query,
                agent_id=agent_id,
                timeout_sec=_DELEGATED_MEMORY_RECALL_TIMEOUT_SEC,
                label=f"delegated {sub_agent.name} archival_recall",
            )
        )
        if memory_policy.archival_auto_recall
        else None
    )
    conversation_task = (
        asyncio.create_task(
            auto_recall_conversations(
                memory_policy=memory_policy,
                user_id=user_id,
                agent_id=agent_id,
                query=query,
                exclude_conversation_id=conversation_id,
                timeout_sec=_DELEGATED_MEMORY_RECALL_TIMEOUT_SEC,
                label=f"delegated {sub_agent.name} conversation_recall",
            )
        )
        if agent_id and memory_policy.conversation_auto_recall
        else None
    )
    archival_recall, conversation_recall = await asyncio.gather(
        archival_task or asyncio.sleep(0, result=None),
        conversation_task or asyncio.sleep(0, result=None),
    )
    if archival_recall is not None and archival_recall.matches:
        child_context.set_archival_recall_items(build_archival_recall_items(list(archival_recall.matches)))
    if conversation_recall is not None and conversation_recall.matches:
        # Local import avoids a framework/tools bootstrap cycle.
        from tools.conversations._render import (
            format_conversation_recall_best_effort,
        )

        body = await format_conversation_recall_best_effort(
            list(conversation_recall.matches),
            max_total_chars=memory_policy.conversation_max_chars,
            max_matches=memory_policy.conversation_limit,
            timeout_sec=_DELEGATED_MEMORY_RECALL_TIMEOUT_SEC,
            label=f"delegated {sub_agent.name} format_conversation_recall",
        )
        if body:
            child_context.user_prompt_reminder_blocks.append(named_context_block("past_conversations", body))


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
    # User OAuth failures require an inline connection action even when the
    # caller omits diagnostic tool events. Preserve the child call identity.
    if event.type == EventType.ERROR and isinstance(event.content, dict):
        content = event.content
        error_info = content.get("error_info")
        details = error_info.get("details") if isinstance(error_info, dict) else content.get("details")
        if (
            content.get("error_type") in {"MCP_AUTH_REQUIRED", "MCP_REAUTH_REQUIRED"}
            and isinstance(details, dict)
            and details.get("auth_type") == "oauth"
            and details.get("credential_scope") == "user"
        ):
            return True
    return is_sub_agent and _is_nested_reasoning_event(event)


def _interaction_wait_key(event: Event) -> str:
    return event.interaction_content["id"]


def _get_call_display_metadata(
    *,
    tool_obj: Any,
    tool_args: dict[str, Any],
) -> dict[str, Any] | None:
    display_metadata = tool_obj.get_display_metadata()
    get_call_display_metadata = getattr(tool_obj, "get_display_metadata_for_call", None)
    if not callable(get_call_display_metadata):
        return display_metadata
    return cast(
        dict[str, Any] | None,
        get_call_display_metadata(tool_args=tool_args, display_metadata=display_metadata),
    )


def _background_display_config(display_metadata: dict[str, Any] | None) -> dict[str, str]:
    if not display_metadata:
        return {}

    display_config: dict[str, str] = {}
    field_map = {
        "display_name": "display_name",
        "icon": "display_icon",
        "icon_color": "display_icon_color",
    }
    for source_key, output_key in field_map.items():
        value = display_metadata.get(source_key)
        if isinstance(value, str) and value:
            display_config[output_key] = value
    return display_config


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


def _has_declared_progress(tool_obj: Any, *, is_sub_agent: bool) -> bool:
    if tool_obj is None:
        return False
    if is_sub_agent:
        return bool(type(tool_obj)._sub_agent_definition.progress_phrases)
    progress_updates = getattr(tool_obj, "progress_updates", None)
    if progress_updates is None:
        # Lightweight test doubles or custom executable shims may stream their
        # own live progress without exposing Tool's declarative attribute. Treat
        # unknown non-Tool surfaces as self-managed; real Tool instances always
        # define ``progress_updates``.
        return True
    return bool(progress_updates)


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
            f"Tool result for call_id {tool_call_id!r} has invalid retrieval_source: {exc}; skipping retrieval hint",
            event="tool_result.invalid_retrieval_source",
            data={"tool_call_id": tool_call_id, "retrieval_source": retrieval_source},
        )
        return None


def _get_effective_approval_config(tool_manager: Any, tool_obj: Any, tool_name: str) -> Any:
    getter = getattr(tool_manager, "get_effective_approval_config", None)
    if callable(getter):
        return getter(tool_name)
    return getattr(tool_obj, "approval_config", None)


def _synthetic_progress_event(
    *,
    context: ExecutionContext,
    tool_call_id: str,
    tool_name: str,
    phase: str,
    status: str,
    display_metadata: dict[str, Any] | None,
) -> Event:
    payload = ToolProgress(phase=phase, status=status)
    metadata = EventMetadata(
        icon=(display_metadata or {}).get("icon"),
        icon_color=(display_metadata or {}).get("icon_color"),
        animation_type=(display_metadata or {}).get("animation_type"),
        display_name=(display_metadata or {}).get("display_name") or tool_name,
        description=(display_metadata or {}).get("description"),
        content_type=TOOL_PROGRESS_CONTENT_TYPE,
        show_prompt_to_user=(display_metadata or {}).get("show_prompt_to_user", False),
        show_in_timeline=(display_metadata or {}).get("show_in_timeline", True),
        show_in_panel=False,
        source_type=(display_metadata or {}).get("source_type"),
        additional_data={"live_output": True, "synthetic_progress": True},
    )
    return Event.delta(
        call_id=tool_call_id,
        content=payload.model_dump(),
        parent_call_id=context.call_id,
        root_call_id=context.root_call_id,
        metadata=metadata,
        seq=context.next_seq(),
    )


def _read_max_concurrent_tools_from_env() -> int:
    """Read and validate the tool-concurrency cap from env.

    Invalid values should not crash module import, because ``tool_executor`` is
    imported during core app startup.
    """
    raw_value = os.getenv("AGENTFLOW_MAX_CONCURRENT_TOOLS", "10")
    try:
        parsed_value = int(raw_value)
    except (TypeError, ValueError):
        logger.warning(f"Invalid AGENTFLOW_MAX_CONCURRENT_TOOLS={raw_value!r}; defaulting to 10")
        return 10

    if parsed_value < 1:
        logger.warning(f"AGENTFLOW_MAX_CONCURRENT_TOOLS must be >= 1; got {parsed_value}. Using 1.")
        return 1
    return parsed_value


# Concurrency cap for parallel tool_calls in a single turn. A hallucinated
# 100-tool response or a pathological prompt would otherwise exhaust DB
# pools / API limits / asyncio. Excess calls queue on the semaphore.
MAX_CONCURRENT_TOOLS = _read_max_concurrent_tools_from_env()


@dataclasses.dataclass(frozen=True)
class _DispatchDescriptor:
    """Sub-agent-vs-tool dispatch constants, resolved once per ``_run_single_tool``.

    Unifies the role/job_id_prefix/operation strings and the non-blocking
    ``require_approval`` start-event payload that were previously derived at
    several sites across the four-way (sub-agent/tool × blocking/non-blocking)
    branch.
    """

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
    turn_reasoning_items: dict[str, Any] | None
    turn_reasoning_anchor_call_id: str | None
    citation_invocation: CitationInvocation | None = None
    turn_thinking_blocks: list[dict[str, Any]] | None = None
    turn_reasoning_provenance: dict[str, str] | None = None
    assistant_tool_turn_index: int = 0
    trace_parent_call_id: str | None = None
    # The first execution-row write that failed in this batch. The batch raises it once every task has settled.
    persistence_error: ToolExecutionPersistenceError | None = None
    parked: DelegationParked | None = None
    turn_budget_checkpoint: dict[str, int | bool] | None = None
    # Children whose relationship to this agent was revoked or changed since the runtime was built.
    unavailable_sub_agent_ids: frozenset[str] = frozenset()
    # Seqs of rows the batch's tools consumed but did not write (an inline
    # parent reply), reported through each tool runtime's ``consumed_seqs``.
    consumed_seqs: list[int] = dataclasses.field(default_factory=list)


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
        logger.warning(
            "Tool result caching failed after successful execution; preserving the full result",
            data={"tool_name": tool_name, "tool_call_id": tool_call_id, "error": str(exc)},
        )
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

    artifact_ids = tool_result_artifact_ids(result)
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


@dataclasses.dataclass(frozen=True)
class _PreparedToolCall:
    tool_name: str
    tool_call_id: str
    raw_args: str
    tool_args: dict[str, Any]
    tool_obj: Any
    tool_call_signature: tuple[str, str] | None
    prior_result: dict[str, Any] | None
    is_sub_agent: bool
    sub_agent_control_field_names: frozenset[str]
    tool_blocking: bool
    display_metadata: dict[str, Any] | None
    effective_approval: Any
    # The workspace's argument locks for a plain tool as this call runs with them.
    locked_arguments: dict[str, Any]


# --- Pure helpers extracted from ToolExecutor.execute() for testability ---


def _normalize_background_status(raw_status: Any) -> str:
    return public_async_job_status(raw_status, default="running")


def _require_background_internal_auth(*, operation: str, tool_name: str) -> str:
    tenant_id = get_tenant_id()
    user_id = get_user_id()
    if not tenant_id or not user_id:
        raise ValueError(
            f"Non-blocking {operation} '{tool_name}' requires tenant and user context for background execution."
        )
    if not get_internal_api_token():
        raise ValueError(
            f"Non-blocking {operation} '{tool_name}' requires INTERNAL_API_TOKEN. "
            "Background jobs do not persist request bearer tokens; they must run via internal proxy auth."
        )
    return "internal_proxy"


def _require_tool_auth_policy(*, tool_obj: Any, tool_name: str, tool_blocking: bool) -> None:
    require_tool_runtime_policy(
        tool_name=tool_name,
        auth=tool_obj.auth,
        supports_async=tool_obj.supports_async,
        blocking=tool_blocking,
    )


def _background_job_id(context: ExecutionContext, job_id_prefix: str, tool_call_id: str) -> str:
    """A background job and its execution rows belong to one conversation, so dispatch without one fails."""
    if not context.conversation_id:
        raise ValueError(f"Non-blocking dispatch of tool call {tool_call_id!r} requires a conversation.")
    return async_job_id(job_id_prefix, context.conversation_id, tool_call_id)


def _build_non_blocking_result(*, status: str, job_id: str, tool_call_id: str) -> dict[str, str]:
    return {
        "status": status,
        "task_id": job_id,
        "tool_call_id": tool_call_id,
        "mode": "non_blocking",
    }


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
    persisted_result = sub_agent_result_for_parent(result) if is_sub_agent else result
    return tool_result_to_storage(persisted_result)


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
    # A committed background admission belongs to its job, not to the
    # cancellation token of the turn that returned its handle.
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
    runner_close_phase: TracePhase | None = None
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
                logger.error(
                    f"Tool/sub-agent {tool_name} ({tool_call_id}) timed out waiting for next event",
                    data={
                        "tool_name": tool_name,
                        "call_id": tool_call_id,
                        "timeout_seconds": event_timeout,
                    },
                )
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

            _close_runner_start_phase(result={"started": True})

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
                tool_result_artifact_ids(event_with_seq.content.get("result"))

            is_user_interaction_event = event_with_seq.type in USER_INTERACTION_EVENT_TYPES
            if event_with_seq.starts_user_interaction_wait:
                pending_runner_interactions.add(_interaction_wait_key(event_with_seq))
            elif event_with_seq.type in USER_INTERACTION_WAIT_TERMINAL_EVENTS:
                pending_runner_interactions.discard(_interaction_wait_key(event_with_seq))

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
                result.reasoning_effort = (event_with_seq.content.get("custom_metrics") or {}).get(
                    "primary_reasoning_effort"
                )
                break
            elif event_with_seq.type == EventType.ERROR and event_with_seq.call_id == tool_call_id:
                result.final_result = _terminal_error_result(event_with_seq.content, tool_name)
                result.terminal_part_seq = event_with_seq.seq
                result.terminal_event_seen = True
                result.terminal_error_seen = True
                result.terminal_error_forwarded = forwarded_to_client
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
        aclose = getattr(runner_iter, "aclose", None)
        if aclose is not None:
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

    return result


def _canonical_tool_call_arguments(raw_args: Any) -> str:
    if isinstance(raw_args, str):
        try:
            return f"json:{json.dumps(json.loads(raw_args), sort_keys=True, separators=(',', ':'), ensure_ascii=False)}"
        except json.JSONDecodeError:
            return f"raw-str:{raw_args}"
    try:
        canonical_json = json.dumps(raw_args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return f"{type(raw_args).__name__}:{canonical_json}"
    except TypeError:
        return f"{type(raw_args).__name__}:{repr(raw_args)}"


def _repeated_failed_tool_call_result(tool_name: str, prior_result: dict[str, Any]) -> dict[str, Any]:
    previous_error = prior_result.get("error_message")
    if not isinstance(previous_error, str) or not previous_error:
        previous_error = "the previous attempt failed"
    error_type = prior_result.get("error_type")
    if not isinstance(error_type, str) or not error_type:
        error_type = "ToolExecutionError"
    return {
        "error_message": (
            f"This exact call to '{tool_name}' already failed during this run with: {previous_error}. "
            "Use different arguments, choose another tool, or stop and explain the failure."
        ),
        "error_type": "RepeatedFailedToolCall",
        "previous_error_type": error_type,
        "previous_error_message": previous_error,
        "retryable": False,
    }


async def _record_repeated_failed_tool_call(
    *,
    batch: "_ToolCallBatch",
    tool_call_id: str,
    tool_name: str,
    prior_result: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    context = batch.context
    repeated_result = _repeated_failed_tool_call_result(tool_name, prior_result)
    terminal_part_seq = context.next_seq()
    await batch.event_queue.put(
        Event.error(
            call_id=tool_call_id,
            error_message=repeated_result["error_message"],
            error_type=repeated_result["error_type"],
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=terminal_part_seq,
        )
    )
    return repeated_result, terminal_part_seq


def _remember_failed_tool_call(
    failed_results: dict[tuple[str, str], dict[str, Any]],
    *,
    tool_call_id: str | None,
    tool_name: str | None,
    tool_call_signature: tuple[str, str] | None,
    tool_result_data: dict[str, Any],
) -> None:
    result = tool_result_data.get("result")
    if (
        tool_call_id
        and not tool_result_data.get("success")
        and tool_name
        and tool_call_signature is not None
        and isinstance(result, dict)
        and result.get("error_type") not in {"RepeatedFailedToolCall", "ToolPersistenceError"}
    ):
        if len(failed_results) >= MAX_FAILED_TOOL_CALL_RESULTS and tool_call_signature not in failed_results:
            failed_results.pop(next(iter(failed_results)))
        failed_results.setdefault(tool_call_signature, result)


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


def _record_background_task(
    context: ExecutionContext,
    result_payload: dict[str, Any],
    tool_name: str,
    *,
    display_metadata: dict[str, Any] | None = None,
) -> None:
    """Surface non-blocking task handles on root END metrics."""
    tasks = context.get_custom_metrics().get("background_tasks", [])
    if not isinstance(tasks, list):
        tasks = []
    task = {
        "task_id": result_payload.get("task_id"),
        "tool_call_id": result_payload.get("tool_call_id"),
        "tool_name": tool_name,
        "status": result_payload.get("status"),
        "mode": result_payload.get("mode"),
    }
    task.update(_background_display_config(display_metadata))
    tasks.append(task)
    context.add_custom_metric("background_tasks", tasks)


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
    name = (tool_call.get("function") or {}).get("name")
    return name if isinstance(name, str) and name else None


def _is_well_formed_tool_call(tool_call: dict[str, Any]) -> bool:
    """A tool call the executor can run: non-empty string ``id`` AND ``function.name``.

    Mirrors the normalization in ``_run_single_tool`` (whitespace-only counts as
    missing) so the assistant message, the dispatch loop, and the appended tool
    result rows are all derived from the SAME set — a malformed call must never
    be advertised in the assistant message without a matching ``tool`` result.
    """
    raw_id = tool_call.get("id")
    name = (tool_call.get("function") or {}).get("name")
    return isinstance(raw_id, str) and bool(raw_id.strip()) and isinstance(name, str) and bool(name.strip())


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


def _background_child_context(child_context: RuntimeContext, *, task_id: str) -> RuntimeContext:
    """The run context a background (non-blocking) delegated child runs with.

    A background child runs in a worker after its parent's turn has moved on;
    no client is waiting on it to answer a question or an approval, so it runs
    as a non-interactive child and is not offered user-prompting tools. It
    carries its own job id, which offers it the background-only tools
    (``requires_background_run``) such as ``message_parent``.
    """
    background_context = child_context.copy()
    background_context.interactive_client = False
    background_context.background_task_id = task_id
    return background_context


def _message_role(message: dict[str, Any]) -> str:
    role = message.get("role")
    if hasattr(role, "value"):
        role = role.value
    return str(role)


def _message_references_tool(message: dict[str, Any], tool_name: str) -> bool:
    if _message_role(message) == MessageRole.TOOL:
        return message.get("name") == tool_name
    tool_calls = message.get("tool_calls")
    if not isinstance(tool_calls, list):
        return False
    for tool_call in tool_calls:
        if not isinstance(tool_call, dict):
            continue
        if _tool_call_function_name(tool_call) == tool_name:
            return True
    return False


def _sub_agent_scoped_history_known_empty(
    context: ExecutionContext,
    *,
    tool_name: str,
    before_seq: int,
    assistant_tool_turn_index: int,
) -> bool:
    """Return True only when in-memory root history proves this sub-agent has no prior segment."""
    prior_messages = context.conversation_history[:assistant_tool_turn_index]
    if not prior_messages:
        # An active context can be hydrated without its earlier root history.
        # Only a present first user message proves this is a first contact;
        # an empty slice must still consult persisted conversation parts.
        return False

    prior_seqs = [message_seq(message) for message in prior_messages]

    if all(seq is None for seq in prior_seqs):
        return len(prior_messages) == 1 and _message_role(prior_messages[0]) == MessageRole.USER

    if any(seq is None for seq in prior_seqs):
        return False

    return not any(
        isinstance(seq, int) and seq < before_seq and _message_references_tool(message, tool_name)
        for message, seq in zip(prior_messages, prior_seqs, strict=True)
    )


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


def _drain_dispatch_phase_events(
    context: ExecutionContext,
    recorder: TracePhaseRecorder | None,
    phase_events: list[Event],
) -> list[Event]:
    """Return the phase events collected around one awaited block, inner first.

    Both lists are fully populated on the success and the failure path alike.
    """
    inner_events = list(recorder.events) if recorder is not None else []
    for event in inner_events:
        queue_trace_phase_persistence(context, event)
    return inner_events + phase_events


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


async def _emit_non_blocking_start(
    *,
    event_queue: "asyncio.Queue[Event | None]",
    context: ExecutionContext,
    role: str,
    tool_call_id: str,
    tool_name: str,
    tool_args: dict[str, Any],
    display_metadata: dict[str, Any] | None,
    execution_status: str,
    extra_additional_data: dict[str, Any] | None = None,
) -> None:
    additional: dict[str, Any] = {
        "non_blocking": True,
        "execution_status": execution_status,
    }
    if extra_additional_data:
        additional.update(extra_additional_data)
    await event_queue.put(
        Event.start(
            call_id=tool_call_id,
            name=tool_name,
            role=role,
            input=tool_args,
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            metadata=EventMetadata(
                icon=(display_metadata or {}).get("icon"),
                icon_color=(display_metadata or {}).get("icon_color"),
                animation_type=(display_metadata or {}).get("animation_type"),
                display_name=(display_metadata or {}).get("display_name") or tool_name,
                description=(display_metadata or {}).get("description"),
                content_type=(display_metadata or {}).get("content_type") or "json",
                show_prompt_to_user=(display_metadata or {}).get("show_prompt_to_user", False),
                show_in_timeline=(display_metadata or {}).get("show_in_timeline", True),
                show_in_panel=(display_metadata or {}).get("show_in_panel", False),
                source_type=(display_metadata or {}).get("source_type"),
                additional_data=additional,
            ),
            seq=context.next_seq(),
        )
    )


def _tool_request_extra_metadata(
    batch: _ToolCallBatch,
    tool_call: dict[str, Any],
    tool_call_id: str,
    saved_mock: EvaluationToolMock | None,
    filled_arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """Persist the call's mock identity, provider reasoning/signature provenance and framework-filled arguments.

    The request row's ``input_data`` stays what the model emitted, because it replays to the model as its own
    call; ``filled_arguments`` records the locked and default values the call ran with for people reading its
    input.
    """
    # The turn's encrypted reasoning payload rides on the first
    # tool_request row so history rebuilds can re-attach it to
    # the reconstructed assistant tool turn.
    request_extra_metadata: dict[str, Any] | None = (
        {"mocked": True, "tool_id": saved_mock.tool_id, "contract_hash": saved_mock.contract_hash}
        if saved_mock is not None
        else None
    )
    if batch.turn_reasoning_items is not None and tool_call_id == batch.turn_reasoning_anchor_call_id:
        request_extra_metadata = {
            **(request_extra_metadata or {}),
            "reasoning_items": batch.turn_reasoning_items,
        }
    if batch.turn_thinking_blocks and tool_call_id == batch.turn_reasoning_anchor_call_id:
        if request_extra_metadata is None:
            request_extra_metadata = {}
        request_extra_metadata["thinking_blocks"] = batch.turn_thinking_blocks
        request_extra_metadata[REASONING_PROVENANCE_KEY] = batch.turn_reasoning_provenance
    # This call's Gemini thought signature (split out of the
    # LiteLLM-encoded tool call id by the agent stream loop).
    # Persisted per tool_request row so history rebuilds can
    # replay it on the reconstructed tool_calls entry.
    provider_fields = tool_call.get("provider_specific_fields")
    thought_signature = provider_fields.get("thought_signature") if isinstance(provider_fields, dict) else None
    if isinstance(thought_signature, str) and thought_signature:
        if request_extra_metadata is None:
            request_extra_metadata = {}
        request_extra_metadata["thought_signature"] = thought_signature
    if filled_arguments:
        request_extra_metadata = {**(request_extra_metadata or {}), FILLED_ARGUMENTS_KEY: filled_arguments}
    return request_extra_metadata


class ToolExecutor:
    """Concurrent tool-call execution with event streaming, history updates,
    and DB persistence. Sub-agents are looked up via ``tool_manager`` by
    ``entry.role == ExecutionType.SUB_AGENT`` — no parallel registry.
    """

    def __init__(
        self,
        tool_manager: "ToolManager",
        memory_manager: "ConversationMemoryManager",
        agent_name: str,
        agent_id: str | None = None,
        sub_agent_parent_id: str | None = None,
        expected_tool_fingerprints: dict[str, str] | None = None,
        expected_sub_agent_fingerprints: dict[str, str] | None = None,
        agent_state_scope_key: str | None = None,
        allowed_tool_names: set[str] | None = None,
        own_assignment_agent_id: str | None = None,
        own_assignment_tool_names: frozenset[str] = frozenset(),
        own_tool_fingerprints: dict[str, str] | None = None,
        runtime_tool_fingerprints: dict[str, str] | None = None,
    ):
        self.tool_manager = tool_manager
        self.memory_manager = memory_manager
        self.agent_name = agent_name
        # ``agent_id`` is the agent whose tool assignments are checked (a
        # tool-inheriting scoped sub-agent points it at its parent).
        # ``sub_agent_parent_id`` is the relationship parent id — always this
        # runtime's own DB id — so a
        # scoped agent dispatching its own children queries its own edges, not
        # its parent's.
        self.agent_id = agent_id
        self.sub_agent_parent_id = sub_agent_parent_id if sub_agent_parent_id is not None else agent_id
        self.expected_tool_fingerprints = expected_tool_fingerprints
        self.expected_sub_agent_fingerprints = expected_sub_agent_fingerprints
        self.agent_state_scope_key = agent_state_scope_key
        self.allowed_tool_names = allowed_tool_names
        # A tool-inheriting worker also holds its own assignments of the
        # background-only tools; those names are checked against its own id.
        if own_assignment_tool_names and own_assignment_agent_id is None:
            raise ValueError("own_assignment_tool_names requires own_assignment_agent_id")
        self.own_assignment_agent_id = own_assignment_agent_id
        self.own_assignment_tool_names = own_assignment_tool_names
        self.own_tool_fingerprints = own_tool_fingerprints
        self.runtime_tool_fingerprints = runtime_tool_fingerprints
        # Agent._prepare_run creates one ToolExecutor for one _do() run. Keep
        # failed-call memory across execute() calls in that run so the model's
        # next loop iteration cannot pay for the same failed call again.
        self._failed_tool_call_results: dict[tuple[str, str], dict[str, Any]] = {}

    @staticmethod
    def _require_sub_agent_id(tool_obj: Any, tool_name: str) -> str:
        """Resolve a sub-agent tool's DB id, failing closed when it has none."""
        child_id = getattr(tool_obj, "_db_agent_id", None) or getattr(tool_obj, "id", None)
        if child_id is None:
            raise RuntimeError(
                f"Sub-agent tool '{tool_name}' has no resolvable agent id; cannot revalidate its dispatch permission."
            )
        return str(child_id)

    def _tool_authorization_name(self, tool_name: str) -> str:
        """Connection-only capabilities retain their selected provider's authority."""
        from framework.mcp.connection_prompt import McpConnectionPromptTool
        from framework.mcp.runtime_tool import McpTool

        tool = self.tool_manager.get_tool(tool_name)
        if isinstance(tool, McpConnectionPromptTool):
            assigned = self.tool_manager.get_tool(tool.assigned_tool_name)
            if not isinstance(assigned, McpTool) or assigned.mcp_config.server_id != tool.server_id:
                raise ValueError(f"Connection capability '{tool_name}' has no assigned MCP tool")
            return assigned.name
        return tool_name

    def _unavailable_sub_agent_error(self, tool_name: str, unavailable_ids: frozenset[str]) -> ToolNotFoundError:
        """The tool result for a call to a child this agent may no longer delegate to."""
        available = sorted(
            sub_agent.name
            for sub_agent in self.tool_manager.iter_sub_agents()
            if self._require_sub_agent_id(sub_agent, sub_agent.name) not in unavailable_ids
            and (self.allowed_tool_names is None or sub_agent.name in self.allowed_tool_names)
        )
        return ToolNotFoundError(
            f"`{tool_name}` is not available from `{self.agent_name}`; available sub-agents: "
            f"{', '.join(f'`{name}`' for name in available) or 'none'}.",
            tool_name=tool_name,
        )

    def _tool_assignment_owner(self, tool_name: str) -> tuple[str | None, dict[str, str] | None]:
        """The agent whose active assignment authorizes ``tool_name``, and its expected fingerprints."""
        if tool_name in self.own_assignment_tool_names:
            return self.own_assignment_agent_id, self.own_tool_fingerprints
        return self.agent_id, self.expected_tool_fingerprints

    def _build_tool_execution_recheck(self, tool_name: str) -> "Callable[[], Awaitable[None]] | None":
        """Callback that revalidates one plain tool after an approval wait."""
        authorization_name = self._tool_authorization_name(tool_name)
        agent_id, expected = self._tool_assignment_owner(authorization_name)
        if agent_id is None:
            return None

        async def _recheck() -> None:
            db = await get_database()
            await require_active_agent_tools(
                db,
                agent_id,
                {authorization_name},
                expected,
                runtime_fingerprints=self.runtime_tool_fingerprints,
            )

        return _recheck

    def _build_sub_agent_execution_recheck(self, child_id: str) -> "Callable[[], Awaitable[None]] | None":
        """Callback that revalidates one sub-agent relationship after approval."""
        if self.sub_agent_parent_id is None:
            return None
        parent_id = self.sub_agent_parent_id
        expected = self.expected_sub_agent_fingerprints

        async def _recheck() -> None:
            db = await get_database()
            await require_active_sub_agent_relationships(db, parent_id, {child_id}, expected)

        return _recheck

    def _build_tool_execution_guard(self, tool_name: str) -> Any | None:
        """Build the guard Tool enters after its approval workflow returns."""
        authorization_name = self._tool_authorization_name(tool_name)
        agent_id, expected = self._tool_assignment_owner(authorization_name)
        if agent_id is None:
            return None
        return execution_guard(
            agent_id=agent_id,
            tool_names={authorization_name},
            expected_tool_fingerprints=expected,
            runtime_tool_fingerprints=self.runtime_tool_fingerprints,
        )

    def _build_sub_agent_execution_guard(self, child_id: str) -> Any | None:
        """Build the relationship-authority gate for child-agent start."""
        if self.sub_agent_parent_id is None:
            return None
        return execution_start_guard(
            parent_agent_id=self.sub_agent_parent_id,
            child_agent_ids={child_id},
            expected_relationship_fingerprints=self.expected_sub_agent_fingerprints,
        )

    def _resolve_tool_call_for_execution(
        self,
        *,
        tool_name: str,
        raw_args: Any,
    ) -> tuple[Any, tuple[str, str] | None, dict[str, Any] | None]:
        # A retired name replays from stored history; answer it before the scope check so the model is told the
        # replacement call instead of "not available".
        if self.tool_manager.get_tool(tool_name) is None and (retired_error := retired_tool_error(tool_name)):
            raise retired_error
        if self.allowed_tool_names is not None and tool_name not in self.allowed_tool_names:
            raise ValueError(f"Tool '{tool_name}' is not available in this execution scope")

        tool_obj = self.tool_manager.get_tool(tool_name)
        if tool_obj is None:
            raise ValueError(f"Unknown tool or sub-agent: {tool_name}")
        if getattr(tool_obj, "runtime_visibility", "always") == TOOL_RUNTIME_VISIBILITY_DIRECT_ONLY:
            raise ValueError(f"Tool '{tool_name}' is only available through direct tool execution")
        from framework.execution.scoped_runtime import (
            executable_is_enabled_by_runtime_decisions,
            runtime_resource_decisions,
        )

        authorization_name = self._tool_authorization_name(tool_name)
        authorization_tool = self.tool_manager.get_tool(authorization_name)
        if not executable_is_enabled_by_runtime_decisions(
            runtime_resource_decisions(get_auth_principal()),
            executable=authorization_tool,
            resource_name=authorization_name,
        ):
            raise ValueError(f"Executable '{tool_name}' is not available in this execution scope")

        if tool_obj.role not in (ExecutionType.AGENT, ExecutionType.SUB_AGENT):
            from framework.extensions.tool_runtime_policy import require_tool_runtime_enabled

            require_tool_runtime_enabled(authorization_name)

        tool_call_signature = (tool_name, _canonical_tool_call_arguments(raw_args))
        return tool_obj, tool_call_signature, self._failed_tool_call_results.get(tool_call_signature)

    async def execute(
        self,
        tool_calls: list[dict[str, Any]],
        context: ExecutionContext,
        *,
        content: str = "",
        reasoning_content: str = "",
        thinking_blocks: list[dict[str, Any]] | None = None,
        reasoning_provenance: dict[str, str] | None = None,
        reasoning_items: dict[str, Any] | None = None,
        params: LLMCallOverrides = LLMCallOverrides(),
        request_context: RuntimeContext | None = None,
        system_messages: list[dict[str, Any]] | None = None,
        runtime_context_messages: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        response_reserve_tokens: int | None = None,
        trace_parent_call_id: str | None = None,
        turn_budget_checkpoint: dict[str, int | bool] | None = None,
    ) -> "AsyncIterator[Event]":
        """Execute tool calls concurrently and yield events.

        ``trace_parent_call_id`` is the caller's open ``dispatch_tool_calls``
        trace phase. When set, the executor records its internal phases as
        children of it so a tool turn explains where its wall clock went; when
        ``None`` (direct callers, tests) no diagnostic rows are produced.
        """
        if not tool_calls:
            return

        ensure_request_cache()

        # Drop malformed tool calls (empty/None id or missing function.name)
        # BEFORE anything derives from ``tool_calls``. The assistant message,
        # dispatch loop, abort fallback, and post-loop result-row
        # reconstruction must all see the SAME well-formed set — otherwise a
        # malformed entry gets advertised in the assistant message with no
        # matching ``tool`` result, and the next LLM request 400s
        # ("tool_calls must be followed by tool results"). Record each drop on
        # the context-error channel so it surfaces on END metrics rather than
        # being silently swallowed.
        well_formed: list[dict[str, Any]] = []
        for tool_call in tool_calls:
            if _is_well_formed_tool_call(tool_call):
                well_formed.append(tool_call)
                continue
            malformed = ValueError(
                f"Dropped malformed tool call (id={tool_call.get('id')!r}, "
                f"name={(tool_call.get('function') or {}).get('name')!r})"
            )
            logger.warning(
                str(malformed),
                data={
                    "agent.name": self.agent_name,
                    "tool_call_id": tool_call.get("id"),
                    "function_name": (tool_call.get("function") or {}).get("name"),
                },
            )
            _record_context_error(context, "ToolExecutor.malformed_tool_call", malformed)
        tool_calls = well_formed
        if not tool_calls:
            return

        # Cached Agent objects are construction accelerators, never execution
        # permission. Recheck the whole plain-tool batch against the active DB
        # assignment snapshot immediately before creating any runners. Plain
        # tools validate assignment/config identity; sub-agents validate the
        # active parent-child relationship.
        requested_tool_names: set[str] = set()
        requested_sub_agent_ids: set[str] = set()
        for tool_call in tool_calls:
            name = _tool_call_function_name(tool_call)
            if name is None:
                continue
            tool_obj = self.tool_manager.get_tool(name)
            if tool_obj is None:
                # Unknown tool names are left for the dispatch loop, which fails
                # them with tool-not-found; there is no assignment to recheck.
                continue
            if tool_obj.role == ExecutionType.SUB_AGENT:
                requested_sub_agent_ids.add(self._require_sub_agent_id(tool_obj, name))
            else:
                requested_tool_names.add(self._tool_authorization_name(tool_obj.name))

        # At most two owners (the inherited scope and this worker's own
        # background-only assignments), checked in one session.
        tool_names_by_owner: dict[str, tuple[set[str], dict[str, str] | None]] = {}
        for requested_name in sorted(requested_tool_names):
            owner_id, owner_fingerprints = self._tool_assignment_owner(requested_name)
            if owner_id is not None:
                tool_names_by_owner.setdefault(owner_id, (set(), owner_fingerprints))[0].add(requested_name)
        recheck_tools = bool(tool_names_by_owner)
        recheck_relationships = self.sub_agent_parent_id is not None and bool(requested_sub_agent_ids)
        unavailable_sub_agent_ids: frozenset[str] = frozenset()
        if recheck_tools or recheck_relationships:
            # A DB round trip that every tool in the batch waits behind, on the
            # deliberately small per-tenant pool. It is the serial head of the
            # dispatch phase, so time spent here is not time spent in any tool.
            authorization_events: list[Event] = []
            async with _dispatch_child_phase(
                context=context,
                parent_call_id=trace_parent_call_id,
                emit=authorization_events.append,
                name="authorize_tool_batch",
                label="Authorize tool batch",
                input_data={
                    "tool_names": sorted(requested_tool_names),
                    "sub_agent_ids": sorted(requested_sub_agent_ids),
                },
            ):
                db = await get_database()
                async with session_scope(db, None) as recheck_session:
                    for owner_id, (owner_tool_names, owner_fingerprints) in tool_names_by_owner.items():
                        await require_active_agent_tools(
                            db,
                            owner_id,
                            owner_tool_names,
                            owner_fingerprints,
                            session=recheck_session,
                            runtime_fingerprints=self.runtime_tool_fingerprints,
                        )
                    if recheck_relationships:
                        try:
                            await require_active_sub_agent_relationships(
                                db,
                                self.sub_agent_parent_id,
                                requested_sub_agent_ids,
                                self.expected_sub_agent_fingerprints,
                                session=recheck_session,
                            )
                        except InactiveSubAgentRelationshipError as exc:
                            # Calling a child this agent may no longer delegate to is a bad call, not a broken
                            # run: each such call fails as its own tool result and the rest of the batch runs.
                            unavailable_sub_agent_ids = frozenset(exc.child_ids)
            for authorization_event in authorization_events:
                yield authorization_event

        turn_params = dataclasses.replace(
            params,
            model=(
                normalize_supported_model_id(params.model, field_name="model override")
                if params.model is not None
                else None
            ),
        )
        bind_client_capabilities_from_request_context(request_context)
        bind_resource_scopes_from_request_context(request_context)
        bind_tool_approval_policies_from_request_context(request_context)

        tool_calls = [
            _with_replay_stable_arguments(
                tool_call,
                sub_agent_args_schema=self._sub_agent_args_schema(tool_call["function"]["name"]),
            )
            for tool_call in tool_calls
        ]
        # ``thinking_blocks`` are Anthropic extended-thinking blocks with
        # cryptographic signatures — Anthropic REJECTS the next request
        # unless they're replayed verbatim. ``reasoning_content`` is the
        # text concatenation kept for UI/transcript rendering only.
        assistant_msg: dict[str, Any] = {
            "role": MessageRole.ASSISTANT,
            "tool_calls": tool_calls,
        }
        if content and content.strip():
            assistant_msg["content"] = content
        if reasoning_content:
            assistant_msg["reasoning_content"] = reasoning_content
        if thinking_blocks:
            if reasoning_provenance is None:
                raise RuntimeError("Signed reasoning blocks require exact provider provenance")
            assistant_msg["thinking_blocks"] = thinking_blocks
            # The dispatch fence trusts no message implicitly: a live same-turn
            # message states which model signed these blocks exactly like a
            # rebuilt one does, so a later turn on a different model drops them.
            assistant_msg[REASONING_PROVENANCE_KEY] = reasoning_provenance
        # OpenAI encrypted reasoning payload for this turn. Carried on the
        # in-memory assistant message so a mid-run non-chained Responses
        # request (stale previous_response_id fallback) replays reasoning
        # items next to this turn's function_call items, and persisted on the
        # turn's first tool_request row so DB rebuilds round-trip it.
        turn_reasoning_items = reasoning_items or None
        turn_reasoning_anchor_call_id = tool_calls[0].get("id") if reasoning_items or thinking_blocks else None
        if reasoning_items:
            assistant_msg["reasoning_items"] = reasoning_items
        if context.citation_invocation is not None:
            assistant_msg[CITATION_SOURCE_HINT_KEY] = response_source_hint(context.citation_invocation.authority)
        assistant_tool_turn_index = len(context.conversation_history)
        self._append_history_message(context, assistant_msg)

        batch = _ToolCallBatch(
            context=context,
            event_queue=asyncio.Queue(maxsize=200),
            tool_results={},
            tool_request_part_seqs={},
            tool_response_part_seqs={},
            history_cutoff_seq=context.seq_counter,
            assistant_tool_turn_index=assistant_tool_turn_index,
            completed_count=0,
            expected_tools=len(tool_calls),
            params=turn_params,
            request_context=request_context,
            turn_reasoning_items=turn_reasoning_items,
            turn_reasoning_anchor_call_id=turn_reasoning_anchor_call_id,
            citation_invocation=context.citation_invocation,
            turn_thinking_blocks=thinking_blocks,
            turn_reasoning_provenance=reasoning_provenance,
            trace_parent_call_id=trace_parent_call_id,
            unavailable_sub_agent_ids=unavailable_sub_agent_ids,
            turn_budget_checkpoint=turn_budget_checkpoint,
        )

        from framework.observability.tracing import start_span as _te_start_span

        spawned_tasks: list[asyncio.Task[Any]] = []
        dispatch_finalize_phase: TracePhase | None = None
        dispatch_finalize_end: Event | None = None
        dispatch_finalize_error: BaseException | None = None
        _te_dispatch_cm = _te_start_span(
            "tool_executor.dispatch",
            resource=f"{len(tool_calls)}_tools",
            tags={"concurrent_calls": len(tool_calls), "agent.name": self.agent_name},
        )
        _te_dispatch_span = _te_dispatch_cm.__enter__()
        try:
            # All tasks created up-front to keep event ordering aligned with
            # tool_call order; semaphore throttles parallelism, excess waits.
            tool_semaphore = asyncio.Semaphore(MAX_CONCURRENT_TOOLS)

            async def _mark_tool_task_complete() -> bool:
                nonlocal dispatch_finalize_phase
                batch.completed_count += 1
                if batch.completed_count == batch.expected_tools and batch.trace_parent_call_id is not None:
                    dispatch_finalize_phase = TracePhase.start(
                        context,
                        "finalize_tool_dispatch",
                        "Finalize tool dispatch",
                        parent_call_id=batch.trace_parent_call_id,
                        input_data={"tool_call_count": batch.expected_tools},
                    )
                    _enqueue_event_nowait(dispatch_finalize_phase.start_event())
                return batch.completed_count == batch.expected_tools

            async def _record_missing_tool_result(call: dict[str, Any]) -> None:
                tool_call_id = call.get("id")
                if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                    return
                if batch.parked is not None or tool_call_id in batch.tool_results:
                    return

                token = context.cancellation_token
                request_cancelled = token is not None and token.is_set()
                tool_name = _tool_call_function_name(call)
                result = (
                    _interrupted_tool_result(cancelled_outcome(token))
                    if token is not None and request_cancelled
                    else _incomplete_tool_result(tool_name)
                )
                batch.tool_results[tool_call_id] = {
                    "tool_name": tool_name,
                    "result": result,
                    "success": request_cancelled and result["status"] == "cancelled",
                    "retrieval_source": _response_part_type_for_dispatch(False),
                }
                if request_cancelled:
                    _enqueue_event_nowait(
                        Event.end(
                            call_id=tool_call_id,
                            result=result,
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            metadata=(context.metadata or EventMetadata(content_type="json"))
                            .with_content_type("json")
                            .with_terminal_outcome(result["terminal_outcome"], execution_status=result["status"]),
                            seq=context.next_seq(),
                        )
                    )
                    return
                _enqueue_event_nowait(
                    Event.error(
                        call_id=tool_call_id,
                        error_message=result["error_message"],
                        error_type=result["error_type"],
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                        metadata=context.metadata,
                        seq=context.next_seq(),
                    )
                )

            def _enqueue_event_nowait(event: Event) -> None:
                # Used where blocking on the queue would be worse than dropping
                # the event. Terminal events: the ``finally`` below runs under
                # ``asyncio.shield`` so it survives a force-cancel of the tool
                # task, but a shielded ``await queue.put`` on a full
                # (maxsize=200) queue would block past the abort drain's bounded
                # gather and wedge teardown — and the terminal ``tool_results``
                # entry already keeps history/DB consistent, so the event only
                # unsticks the client spinner. Trace phases: a diagnostic span
                # must never stall a tool task, and its row is written
                # by the owning ``Executable.run`` boundary, so a dropped
                # stream event costs live visibility only.
                with contextlib.suppress(asyncio.QueueFull):
                    batch.event_queue.put_nowait(event)

            async def _run_throttled(call: dict[str, Any]) -> None:
                # ``tool_calls`` is the filtered well-formed set, so both are present.
                call_tool_name = _tool_call_function_name(call)
                tool_task_phase = None
                if trace_parent_call_id is not None:
                    tool_task_phase = TracePhase.start(
                        context,
                        "run_tool_task",
                        "Run tool task",
                        parent_call_id=trace_parent_call_id,
                        input_data={"tool_call_id": call.get("id")},
                    )
                    _enqueue_event_nowait(tool_task_phase.start_event())
                slot_wait_phase = None
                try:
                    # A tool only waits for a slot when the batch is wider than
                    # the concurrency cap. Opening this span unconditionally
                    # would attach a zero-length row to every tool call and
                    # measure nothing; opening it only when the semaphore is
                    # already saturated makes "queued behind a sibling"
                    # distinguishable from "running" and costs nothing
                    # otherwise.
                    slot_wait_phase = (
                        TracePhase.start(
                            context,
                            "wait_for_tool_slot",
                            "Wait for tool slot",
                            input_data={
                                "tool_name": call_tool_name,
                                "max_concurrent_tools": MAX_CONCURRENT_TOOLS,
                                "batch_size": len(tool_calls),
                            },
                            parent_call_id=trace_parent_call_id,
                        )
                        if trace_parent_call_id is not None and tool_semaphore.locked()
                        else None
                    )
                    if slot_wait_phase is not None:
                        _enqueue_event_nowait(slot_wait_phase.start_event())
                    # Acquire outside the release guard below: past this point
                    # the slot is held, and if the acquire raises nothing was
                    # taken, so the guard needs no "did I get it" flag.
                    #
                    # The free-slot branch is not redundant with the wrapper.
                    # ``Semaphore.acquire`` does not await when a slot is
                    # available, so a direct ``await`` takes it inside this same
                    # task step and the next sibling to run therefore observes
                    # ``locked()`` and opens its wait span. The wrapper always
                    # routes through ``ensure_future`` + ``asyncio.wait``, which
                    # defers the acquire by one scheduling hop -- long enough for
                    # every sibling in the batch to see a free semaphore, so the
                    # span above would stop opening for the case it exists to
                    # measure. There is nothing to cancel on the free path.
                    if tool_semaphore.locked():
                        await await_with_cancellation(
                            tool_semaphore.acquire(),
                            cancellation_token=context.cancellation_token,
                            call_id=call.get("id") or context.call_id,
                        )
                    else:
                        await tool_semaphore.acquire()
                    if slot_wait_phase is not None:
                        slot_wait_end_event = slot_wait_phase.end_event(context)
                        _enqueue_event_nowait(slot_wait_end_event)
                        queue_trace_phase_persistence(context, slot_wait_end_event)
                        slot_wait_phase = None
                    try:
                        await self._run_single_tool(call, batch)
                    finally:
                        tool_semaphore.release()
                except BaseException as exc:  # noqa: BLE001 — cancellation must close the wait before unwinding
                    if slot_wait_phase is not None:
                        slot_wait_end_event = slot_wait_phase.end_event(
                            context,
                            success=False,
                            error_type=type(exc).__name__,
                            error_message=str(exc),
                        )
                        _enqueue_event_nowait(slot_wait_end_event)
                        queue_trace_phase_persistence(context, slot_wait_end_event)
                    if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
                        raise
                    if isinstance(exc, Exception):
                        _record_context_error(context, "ToolExecutor._run_throttled", exc)
                        return
                    raise
                finally:
                    # Shield so a force-cancel (timeout/cancel abort calls
                    # ``task.cancel()``) cannot re-raise out of the first await and
                    # skip the terminal-result + completion bookkeeping — that would
                    # leave the assistant tool_calls message without a matching
                    # tool-result and wedge the next LLM turn.
                    try:
                        await asyncio.shield(_finalize_tool_task(call, tool_task_phase))
                    except BaseException as exc:  # noqa: BLE001 — preserve control-exception propagation
                        if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
                            raise
                        _record_context_error(context, "ToolExecutor._finalize_tool_task", exc)

            async def _finalize_tool_task(call: dict[str, Any], tool_task_phase: TracePhase | None) -> None:
                all_tasks_complete = False
                task_error: BaseException | None = None
                try:
                    await _record_missing_tool_result(call)
                    all_tasks_complete = await _mark_tool_task_complete()
                except BaseException as exc:
                    task_error = exc
                    all_tasks_complete = batch.completed_count == batch.expected_tools
                    raise
                finally:
                    if tool_task_phase is not None:
                        tool_task_end = tool_task_phase.end_event(
                            context,
                            result={"tool_call_id": call.get("id")},
                            success=task_error is None,
                            error_type=type(task_error).__name__ if task_error else None,
                            error_message=str(task_error) if task_error else None,
                        )
                        _enqueue_event_nowait(tool_task_end)
                        queue_trace_phase_persistence(context, tool_task_end)
                    if all_tasks_complete:
                        # Best-effort, non-blocking: under the shielded finalize a
                        # blocking put on a full queue would stall teardown. The drain
                        # loop also observes completed_count after draining queued
                        # events, so a dropped sentinel cannot wedge completion.
                        with contextlib.suppress(asyncio.QueueFull):
                            batch.event_queue.put_nowait(None)

            for tool_call in tool_calls:
                spawned_tasks.append(asyncio.create_task(_run_throttled(tool_call)))

            from config.settings import DEFAULT_TOOL_TIMEOUT

            max_tool_timeout = float(DEFAULT_TOOL_TIMEOUT)
            for tool_call in tool_calls:
                name = _tool_call_function_name(tool_call)
                if not name:
                    continue
                # The assistant tool_calls message and the runner tasks already
                # exist here, so a manager lookup error must not escape execute()
                # before tool results are reconstructed (that would leave an
                # assistant tool_calls turn with no results and 400 the next LLM
                # request). Degrade to the default timeout for this tool instead.
                resolved_name = name
                tool_obj = None
                with contextlib.suppress(Exception):
                    resolved_name = self.tool_manager.resolve_tool_name(name)
                    tool_obj = self.tool_manager.get_tool(resolved_name)
                max_tool_timeout = max(
                    max_tool_timeout,
                    _execution_timeout_seconds(self.tool_manager, resolved_name, tool_obj, float(DEFAULT_TOOL_TIMEOUT)),
                )
            queue_drain_timeout = max_tool_timeout + 60
            abort = False
            pending_user_interactions: set[str] = set()
            # A full queue can drop the best-effort completion sentinel. Once
            # every task has finalized, drain the queued events and finish
            # without waiting for a sentinel that can no longer arrive.
            while batch.completed_count < batch.expected_tools or not batch.event_queue.empty():
                try:
                    drain_timeout = None if pending_user_interactions else queue_drain_timeout
                    event = await asyncio.wait_for(batch.event_queue.get(), timeout=drain_timeout)
                except asyncio.TimeoutError:
                    logger.error(
                        f"ToolExecutor event queue drain timed out after {queue_drain_timeout}s — "
                        f"possible hung tool task "
                        f"(expected={batch.expected_tools}, completed={batch.completed_count})",
                        data={
                            "timeout_seconds": queue_drain_timeout,
                            "expected_tools": batch.expected_tools,
                            "completed_count": batch.completed_count,
                        },
                    )
                    abort = True
                    break
                if event is None:
                    break
                if event.starts_user_interaction_wait:
                    pending_user_interactions.add(_interaction_wait_key(event))
                elif event.type in USER_INTERACTION_WAIT_TERMINAL_EVENTS:
                    pending_user_interactions.discard(_interaction_wait_key(event))
                yield event
                if context.cancellation_token and context.cancellation_token.is_set():
                    abort = True
                    break

            # On abort (timeout/cancel) cancel running tool tasks, drain
            # their late events (error events from tool except/finally),
            # then flush so every assistant tool_calls message has a
            # matching tool-result message before the next turn.
            if abort:
                for task in spawned_tasks:
                    if not task.done():
                        task.cancel()
                # Drain the queue *concurrently* with the cancellation gather. A
                # task blocked on a full ``maxsize=200`` queue ``put`` would lose
                # its terminal event if we cancelled-and-gathered without a
                # consumer: ``task.cancel()`` interrupts the pending put before the
                # event lands. Keep consuming so those puts complete (and forward
                # their events) while the tasks unwind, all under the bounded 5s
                # budget so a genuinely hung task can't wedge teardown.
                unwind = asyncio.ensure_future(asyncio.gather(*spawned_tasks, return_exceptions=True))
                unwind_deadline = asyncio.get_running_loop().time() + 5.0
                while True:
                    remaining = unwind_deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        drained = await asyncio.wait_for(batch.event_queue.get(), timeout=min(0.05, remaining))
                    except asyncio.TimeoutError:
                        if unwind.done():
                            break
                        continue
                    if drained is not None:
                        yield drained
                if not unwind.done():
                    unwind.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await unwind
                    logger.error(
                        "ToolExecutor tasks did not unwind within 5s after abort; "
                        "some tool-result messages may be missing"
                    )
                token = context.cancellation_token
                request_cancelled = token is not None and token.is_set()
                for tool_call in tool_calls:
                    # ``tool_calls`` is the filtered well-formed set, so every
                    # ``id`` is a non-empty string.
                    tool_call_id = tool_call["id"]
                    if tool_call_id in batch.tool_results:
                        continue
                    tool_name = _tool_call_function_name(tool_call)
                    result = (
                        _interrupted_tool_result(cancelled_outcome(token))
                        if token is not None and request_cancelled
                        else _incomplete_tool_result(tool_name)
                    )
                    batch.tool_results[tool_call_id] = {
                        "tool_name": tool_name,
                        "result": result,
                        "success": request_cancelled and result["status"] == "cancelled",
                        "retrieval_source": _response_part_type_for_dispatch(False),
                    }
                while not batch.event_queue.empty():
                    trailing = batch.event_queue.get_nowait()
                    if trailing is not None:
                        yield trailing
        except BaseException as exc:
            dispatch_finalize_error = exc
            raise
        finally:
            for t in spawned_tasks:
                if not t.done():
                    t.cancel()
            try:
                _te_dispatch_span.set_tag("tools.completed", batch.completed_count)
                _te_dispatch_cm.__exit__(None, None, None)
            except (ValueError, TypeError, RuntimeError):
                pass
            if dispatch_finalize_phase is not None:
                dispatch_finalize_end = dispatch_finalize_phase.end_event(
                    context,
                    result={"tool_call_count": batch.expected_tools},
                    success=dispatch_finalize_error is None,
                    error_type=type(dispatch_finalize_error).__name__ if dispatch_finalize_error else None,
                    error_message=str(dispatch_finalize_error) if dispatch_finalize_error else None,
                )
                dispatch_finalize_phase = None
                queue_trace_phase_persistence(context, dispatch_finalize_end)

        # The queue sentinel means every tool task has finished. Teardown of the
        # queue and the dispatch span still runs before history reconstruction,
        # so keep that serial seam out of the untraced runtime bucket.
        if dispatch_finalize_end is not None:
            yield dispatch_finalize_end
        # A tool call whose rows were not recorded would vanish from the timeline, the trace, and every later
        # history rebuild while its result still reached the model, so the turn fails instead of answering.
        if batch.persistence_error is not None:
            raise batch.persistence_error
        if batch.parked is not None:
            raise batch.parked

        # A tool that consumed a row it did not write (an inline parent reply)
        # reports that row's seq. It lies past this context's block, so every
        # later write must come from a fresh owned block to order after it.
        if context.conversation_id and batch.consumed_seqs and max(batch.consumed_seqs) >= context.seq_counter:
            await adopt_owned_seq_block(context)

        # Rebuild the tool-result history before the memory manager compacts it.
        # This is serial work after the concurrent tools complete, so it must not
        # be included in any tool's own duration.
        history_rebuild_phase_events: list[Event] = []
        try:
            async with _dispatch_child_phase(
                context=context,
                parent_call_id=trace_parent_call_id,
                emit=history_rebuild_phase_events.append,
                name="rebuild_tool_result_history",
                label="Rebuild tool-result history",
                input_data={"tool_call_count": len(tool_calls)},
            ) as history_rebuild_span:
                # Update conversation history with tool results
                def _tool_history_seq(tool_call_id: str) -> int | None:
                    if tool_call_id in batch.tool_response_part_seqs:
                        return batch.tool_response_part_seqs[tool_call_id]
                    return batch.tool_request_part_seqs.get(tool_call_id)

                def _sort_key(call: dict[str, Any]) -> tuple[int, str]:
                    cid = call["id"]
                    seq = _tool_history_seq(cid)
                    return (seq if seq is not None else 0, cid)

                # ``tool_calls`` is the filtered well-formed set: every entry has a
                # non-empty string ``id``, so each appended ``tool`` result row matches
                # a ``tool_calls`` entry on the assistant message built above.
                for tool_call in sorted(tool_calls, key=_sort_key):
                    tool_call_id = tool_call["id"]
                    result = batch.tool_results.get(tool_call_id)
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
                            history_result = sub_agent_result_for_parent(history_result)
                        active_model = batch.params.model or context.active_model
                        is_success = result["success"]
                        is_kb_document_result = tool_name == "read_kb_document" and is_success
                        if is_kb_document_result and isinstance(history_result, str) and active_model:
                            try:
                                request_messages = list(context.conversation_history)
                                request_messages.extend(system_messages or [])
                                request_messages.extend(runtime_context_messages or [])
                                if tools:
                                    request_messages.append(
                                        {
                                            "role": MessageRole.SYSTEM,
                                            "content": json.dumps(tools, ensure_ascii=False),
                                        }
                                    )
                                occupied_context_tokens = await self.memory_manager.count_history_tokens(
                                    request_messages, model=active_model
                                )
                            except Exception as exc:  # noqa: BLE001 - return a compact error instead of unmeasured source text
                                logger.warning(f"Unable to determine KB document context budget: {exc}")
                                history_result = kb_document_context_budget_unavailable()
                            else:
                                history_result = await asyncio.to_thread(
                                    fit_kb_document_result_to_context_window,
                                    history_result,
                                    model=active_model,
                                    occupied_context_tokens=occupied_context_tokens,
                                    response_reserve_tokens=response_reserve_tokens,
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
                        if isinstance(cached, dict) and cached:
                            history_message[CACHED_TOOL_RESULT_KEY] = cached
                        if result.get("success", True) and context.conversation_id:
                            citation_source = tool_source_hint(
                                result.get("result"),
                                tool_name=tool_name,
                                conversation_id=context.conversation_id,
                                source_call_id=tool_call_id,
                            )
                            if citation_source is not None:
                                history_message[CITATION_SOURCE_HINT_KEY] = citation_source
                        self._append_history_message(
                            context,
                            history_message,
                            seq=_tool_history_seq(tool_call_id),
                        )

                # The assistant tool-call turn was appended before any tool ran, so its
                # source seq (the earliest persisted tool_request row) is only known
                # now. Stamp it on the message itself when it lacks one.
                if (
                    batch.tool_request_part_seqs
                    and 0 <= assistant_tool_turn_index < len(context.conversation_history)
                    and message_seq(context.conversation_history[assistant_tool_turn_index]) is None
                ):
                    context.conversation_history[assistant_tool_turn_index] = {
                        **context.conversation_history[assistant_tool_turn_index],
                        SEQ_KEY: min(batch.tool_request_part_seqs.values()),
                    }

                history_rebuild_span.result["tool_result_count"] = len(batch.tool_results)
        except (Exception, asyncio.CancelledError):
            for trace_event in history_rebuild_phase_events:
                queue_trace_phase_persistence(context, trace_event)
                yield trace_event
            raise
        for trace_event in history_rebuild_phase_events:
            queue_trace_phase_persistence(context, trace_event)
            yield trace_event

        if context.cancellation_token and context.cancellation_token.is_set():
            return

        # Prune conversation history if needed. Retained messages keep their
        # ``_seq`` because the memory manager returns the same dict objects.
        is_sub_agent = bool(context.parent_call_id)
        checkpoint_scope_key = self.agent_state_scope_key if is_sub_agent else None
        # Proactive compaction is folded into this single pass. The preceding
        # LLM turn (the one that emitted these tool calls) wrote the
        # provider-reported ``context_usage_percentage`` to the context. When
        # it crosses the configured threshold, prefer the background-first
        # summary path so the next iteration can continue with a pruned tail
        # and a visible "summarizing context" status instead of waiting on a
        # synchronous summarizer call with no client events. Below the
        # threshold the ordinary window-based retention pass still applies.
        usage_pct = context.get_llm_metrics().get("context_usage_percentage")
        proactive_compaction = False
        if usage_pct:
            threshold = self.memory_manager.config.compaction_threshold_pct
            proactive_compaction = usage_pct > threshold
            if proactive_compaction:
                logger.info(
                    f"Context window usage at {usage_pct:.1f}%; evaluating history compaction "
                    f"(threshold={threshold:.1f}%)"
                )
        # Prefer the resolved model pinned on the context (set by the owning
        # Agent in ``_run_with_history_budget_event``) so the per-call token
        # ceiling fires even when no per-execute ``model`` override is passed.
        # ``batch.params.model`` only covers the rare path where a per-tool
        # call overrides the model.
        background_compaction_scheduled = False

        def _mark_background_compaction_scheduled() -> None:
            # ConversationMemoryManager calls this synchronously only after
            # fire_and_forget accepts the background summarization task. The
            # flag is checked after the await below, so the background progress
            # event cannot be emitted before scheduling is confirmed.
            nonlocal background_compaction_scheduled
            background_compaction_scheduled = True

        # The serial tail of the dispatch phase: every tool has finished, and the
        # turn is still inside ``dispatch_tool_calls`` while history is counted,
        # fitted, checkpointed and — above the threshold — summarised by another
        # LLM call. The memory manager already records that work as phases; it
        # was simply never handed a recorder on the tool-turn path, so the most
        # expensive tail in a dispatch was invisible.
        history_phase_events: list[Event] = []
        memory_trace_recorder = TracePhaseRecorder(context) if trace_parent_call_id is not None else None
        try:
            async with _dispatch_child_phase(
                context=context,
                parent_call_id=trace_parent_call_id,
                emit=history_phase_events.append,
                name="manage_tool_turn_history",
                label="Manage tool-turn history",
                input_data={"message_count": len(context.conversation_history or [])},
            ) as history_span:
                history_model = batch.params.model or context.active_model
                history_before_memory = context.conversation_history or []
                if (
                    history_model is not None
                    and context.conversation_id is not None
                    and (not is_sub_agent or checkpoint_scope_key is not None)
                ):
                    eviction = await evict_tool_results_for_compaction(
                        history_before_memory,
                        conversation_id=context.conversation_id,
                        scope_key=checkpoint_scope_key,
                        model=history_model,
                        memory_manager=self.memory_manager,
                        compaction_forced=False,
                    )
                    if eviction is not None:
                        context.note_history_rewrite("eviction", eviction.removed_tokens)
                context.conversation_history = await self.memory_manager.manage_conversation_history(
                    history_before_memory,
                    conversation_id=context.conversation_id,
                    persist_checkpoint=not is_sub_agent or checkpoint_scope_key is not None,
                    checkpoint_scope_key=checkpoint_scope_key,
                    allow_background_cold_start=proactive_compaction,
                    parent_call_id=context.call_id if is_sub_agent else None,
                    root_call_id=context.root_call_id,
                    active_model=history_model,
                    trigger_reason="context_usage_threshold" if proactive_compaction else None,
                    on_background_summarization_scheduled=(
                        _mark_background_compaction_scheduled if proactive_compaction else None
                    ),
                    trace_recorder=memory_trace_recorder,
                    trace_parent_call_id=history_span.call_id,
                )
                history_span.result["message_count"] = len(context.conversation_history)
                if history_model is not None and context.conversation_history is not history_before_memory:
                    context.note_history_rewrite(
                        "compaction",
                        await self.memory_manager.count_sent_history_tokens(history_before_memory, model=history_model)
                        - await self.memory_manager.count_sent_history_tokens(
                            context.conversation_history, model=history_model
                        ),
                    )
        except HistoryBudgetExceeded as exc:
            for trace_event in _drain_dispatch_phase_events(context, memory_trace_recorder, history_phase_events):
                yield trace_event
            yield Event.error(
                call_id=context.call_id,
                error_message=str(exc),
                error_type="HistoryBudgetExceeded",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                seq=context.next_seq(),
                metadata=context.metadata,
            )
            raise
        for trace_event in _drain_dispatch_phase_events(context, memory_trace_recorder, history_phase_events):
            yield trace_event
        if background_compaction_scheduled:
            yield progress_delta_event(
                ToolProgress(
                    phase="context_compaction",
                    status="Summarizing earlier context in the background",
                ),
                context,
            )
        elif proactive_compaction:
            logger.warning("Context usage exceeded the compaction threshold, but no background summary was scheduled")

    @staticmethod
    def _append_history_message(
        context: ExecutionContext,
        message: dict[str, Any],
        *,
        seq: int | None = None,
    ) -> None:
        if seq is not None:
            message[SEQ_KEY] = seq
        context.conversation_history.append(message)

    async def _dispatch_non_blocking(
        self,
        batch: _ToolCallBatch,
        *,
        role: str,
        job_id_prefix: str,
        operation: str,
        tool_call_id: str,
        tool_name: str,
        tool_args: dict[str, Any],
        filled_arguments: dict[str, Any],
        raw_args: str,
        display_metadata: dict[str, Any] | None,
        extra_config: dict[str, Any] | None = None,
        extra_additional_data: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """Shared non-blocking dispatch for tools and sub-agents."""
        context = batch.context
        job_id = _background_job_id(context, job_id_prefix, tool_call_id)
        background_auth_mode = _require_background_internal_auth(operation=operation, tool_name=tool_name)
        config_payload = {
            "operation": operation,
            "mode": "non_blocking",
            "agent_id": self.agent_id,
            "conversation_id": context.conversation_id,
            "message_id": context.message_id,
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "parent_call_id": context.call_id,
            "root_call_id": context.root_call_id,
            "raw_args": raw_args,
            "persist_trace_phases": context.persist_trace_phases,
        }
        if operation == "sub_agent_async":
            config_payload.update(
                {
                    "request_context": batch.request_context.to_payload()
                    if batch.request_context is not None
                    else None,
                    "model": batch.params.model,
                    "temperature": batch.params.temperature,
                    "max_tokens": batch.params.max_tokens,
                    "top_p": batch.params.top_p,
                    "frequency_penalty": batch.params.frequency_penalty,
                    "presence_penalty": batch.params.presence_penalty,
                    "show_reasoning": batch.params.show_reasoning,
                }
            )
        else:
            config_payload["tool_runtime"] = ToolRuntimeSnapshot.from_request_context(
                batch.request_context
            ).to_payload()
        if extra_config:
            config_payload.update(extra_config)
        config_payload.update(_background_display_config(display_metadata))
        config_payload["background_auth_mode"] = background_auth_mode
        from framework.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
        from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
        from framework.execution.scoped_runtime import capture_runtime_model_policy_overlay

        current_principal = get_auth_principal()
        model_policy_overlay = capture_runtime_model_policy_overlay(current_principal)
        runtime_scope_snapshot = RuntimeScopeSnapshot.capture(current_principal)
        if operation == "sub_agent_async":
            from framework.execution.admitted_runtime_identity import capture_admitted_runtime_identity

            admitted_identity = capture_admitted_runtime_identity(context)
            if admitted_identity is not None:
                config_payload["admitted_runtime_identity"] = admitted_identity.model_dump(mode="json")
        metadata = JobMetadata(
            operation=operation,
            config=config_payload,
            tenant_id=get_tenant_id(),
            budget_context=capture_current_runtime_budget_context_payload(),
            model_policy_overlay=model_policy_overlay,
            runtime_scope_snapshot=runtime_scope_snapshot,
        )
        # ``create_job`` is an upsert: if a job for this ``tool_call_id`` already
        # exists (e.g. a racing duplicate dispatch), it is returned instead of
        # re-inserted, and its persisted status is surfaced. A fresh job starts
        # "queued". The ``_resume_existing_non_blocking`` pre-check upstream
        # already short-circuits the common resume case before any execution
        # rows are written, so reaching here on an existing job is the rare race.
        existing_job = await create_job(
            job_id=job_id,
            user_id=get_user_id(),
            items=[{"tool_call_id": tool_call_id, "tool_name": tool_name, "input": tool_args}],
            metadata=metadata,
        )
        if existing_job is not None:
            status = _normalize_background_status(existing_job.get("status"))
            logger.info(
                "Non-blocking dispatch resumed existing job",
                data={
                    "job_id": job_id,
                    "operation": operation,
                    "tool_name": tool_name,
                    "status": status,
                    "call_id": tool_call_id,
                },
            )
        else:
            status = "queued"
            logger.debug(
                "Non-blocking dispatch created new job",
                data={
                    "job_id": job_id,
                    "operation": operation,
                    "tool_name": tool_name,
                    "status": status,
                    "call_id": tool_call_id,
                },
            )
        await _emit_non_blocking_start(
            event_queue=batch.event_queue,
            context=context,
            role=role,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            tool_args={**tool_args, **filled_arguments},
            display_metadata=display_metadata,
            execution_status=status,
            extra_additional_data=extra_additional_data,
        )
        result = _build_non_blocking_result(status=status, job_id=job_id, tool_call_id=tool_call_id)
        _record_background_task(context, result, tool_name, display_metadata=display_metadata)
        return result

    async def _resume_existing_non_blocking(
        self,
        batch: _ToolCallBatch,
        *,
        role: str,
        job_id_prefix: str,
        tool_call_id: str,
        tool_name: str,
        tool_args: dict[str, Any],
        filled_arguments: dict[str, Any],
        display_metadata: dict[str, Any] | None,
        extra_additional_data: dict[str, Any] | None = None,
    ) -> dict[str, str] | None:
        """Return an existing non-blocking job handle without inserting execution rows."""
        context = batch.context
        job_id = _background_job_id(context, job_id_prefix, tool_call_id)
        existing_job = await get_status(job_id)
        if not existing_job:
            return None

        existing_status = _normalize_background_status(existing_job.get("status"))
        await _emit_non_blocking_start(
            event_queue=batch.event_queue,
            context=context,
            role=role,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            tool_args={**tool_args, **filled_arguments},
            display_metadata=display_metadata,
            execution_status=existing_status,
            extra_additional_data=extra_additional_data,
        )
        result = _build_non_blocking_result(status=existing_status, job_id=job_id, tool_call_id=tool_call_id)
        _record_background_task(context, result, tool_name, display_metadata=display_metadata)
        return result

    async def _reserve_child_seq_block(self, context: ExecutionContext) -> tuple[int, int, int | None]:
        """Reserve a disjoint seq block for one child sub-agent dispatch.

        Returns ``(delegated_query_seq, child_initial_seq, child_seq_block_end)``.
        One round trip reserves two blocks: the child owns the first and the
        dispatching parent adopts the second, so neither ever writes a seq the
        database can hand to a sibling reservation.

        - ``delegated_query_seq`` is the child block's start, so it sorts
          strictly before the child's first part in a seq-ordered rebuild.
        - ``child_initial_seq`` is ``block_start + 1``; the child writes from it
          up to ``child_seq_block_end`` and fails loudly past it.

        Without a conversation nothing is persisted and no unique index applies,
        so the delegated query takes the next live counter value and the child
        simply continues from the live counter.
        """
        if not context.conversation_id:
            delegated_query_seq = context.next_seq()
            return delegated_query_seq, context.seq_counter, None
        from framework.services.conversation_service import ConversationService

        block_size = ConversationService.DEFAULT_SEQ_BLOCK_SIZE
        block_start = await adopt_owned_seq_block(context, child_block_size=block_size)
        return block_start, block_start + 1, block_start + block_size

    async def _persist_sub_agent_setup(
        self,
        *,
        context: ExecutionContext,
        conversation_id: str,
        tool_call_id: str,
        delegated_query: str,
        delegated_query_seq: int,
        archival_recall_metadata: dict[str, Any] | None,
        start_part_coro: Any | None,
        execution_part_started: bool,
        delegated_query_started_at: datetime,
    ) -> tuple[bool, list[tuple[str, BaseException]]]:
        write_coros: list[tuple[str, Any]] = []
        if start_part_coro is not None:
            write_coros.append(("ExecutionService.start_execution_part", start_part_coro))
        write_coros.append(
            (
                "ExecutionService.record_delegated_query",
                ExecutionService.record_delegated_query(
                    conversation_id=conversation_id,
                    parent_call_id=tool_call_id,
                    root_call_id=context.root_call_id,
                    content=delegated_query,
                    seq=delegated_query_seq,
                    started_at=delegated_query_started_at,
                    user_turn_metadata=archival_recall_metadata,
                ),
            )
        )
        results = await asyncio.gather(
            *(coro for _label, coro in write_coros),
            return_exceptions=True,
        )
        start_ok = execution_part_started
        errors: list[tuple[str, BaseException]] = []
        for (label, _coro), result in zip(write_coros, results, strict=False):
            if isinstance(result, BaseException):
                errors.append((label, result))
            elif label == "ExecutionService.start_execution_part":
                start_ok = True
        return start_ok, errors

    async def _prepare_sub_agent_history(
        self,
        batch: _ToolCallBatch,
        *,
        tool_name: str,
        tool_call_id: str,
        history_before_seq: int,
    ) -> list[dict[str, Any]]:
        context = batch.context
        conversation_id = context.conversation_id
        if not conversation_id:
            return []

        if _sub_agent_scoped_history_known_empty(
            context,
            tool_name=tool_name,
            before_seq=history_before_seq,
            assistant_tool_turn_index=batch.assistant_tool_turn_index,
        ):
            context.add_custom_metric("sub_agent_scoped_history_empty_fast_path", True)
            return []

        def _scoped_history_read_error(e: Exception, *, is_retryable: bool) -> ToolExecutionError:
            _record_context_error(context, "get_sub_agent_scoped_history_cached", e)
            return ToolExecutionError(
                message=(
                    f"Failed to load prior scoped history for sub-agent '{tool_name}' "
                    f"({type(e).__name__}). The sub-agent was not dispatched."
                ),
                tool_name=tool_name,
                details={
                    "operation": "get_sub_agent_scoped_history_cached",
                    "cause_type": type(e).__name__,
                    "cause_message": redact_text(str(e)),
                },
                is_retryable=is_retryable,
                execution_id=tool_call_id,
                error_type="SubAgentScopedHistoryReadError",
            )

        retryable_scoped_history_errors = (ConnectionError, TimeoutError, OSError)
        # These known rebuild/read failures, including RuntimeError from the
        # cache/rebuild layer, used to fall through as silent empty history.
        # They now block dispatch so the parent sees visible amnesia risk.
        non_retryable_scoped_history_errors = (RuntimeError, ValueError, TypeError, KeyError, AttributeError)
        scoped_history: list[dict[str, Any]] = []
        try:
            scoped_history = await get_sub_agent_scoped_history_cached(
                conversation_id=conversation_id,
                tool_name=tool_name,
                before_seq=history_before_seq,
            )
        except asyncio.CancelledError:
            raise
        except retryable_scoped_history_errors as e:
            raise _scoped_history_read_error(e, is_retryable=True) from e
        except non_retryable_scoped_history_errors as e:
            raise _scoped_history_read_error(e, is_retryable=False) from e
        return scoped_history

    def _start_sub_agent_setup_task(
        self,
        *,
        context: ExecutionContext,
        tool_call_id: str,
        delegated_query: str,
        delegated_query_seq: int,
        archival_recall_metadata: dict[str, Any] | None,
        start_part_coro: Any | None,
        execution_part_started: bool,
        delegated_query_started_at: datetime,
    ) -> asyncio.Task[tuple[bool, list[tuple[str, BaseException]]]] | None:
        conversation_id = context.conversation_id
        if not conversation_id:
            return None
        return asyncio.create_task(
            self._persist_sub_agent_setup(
                context=context,
                conversation_id=conversation_id,
                tool_call_id=tool_call_id,
                delegated_query=delegated_query,
                delegated_query_seq=delegated_query_seq,
                archival_recall_metadata=archival_recall_metadata,
                start_part_coro=start_part_coro,
                execution_part_started=execution_part_started,
                delegated_query_started_at=delegated_query_started_at,
            )
        )

    def _persist_foreground_interaction(self, event: Event, context: ExecutionContext) -> None:
        """Persist the already-scoped foreground interaction projection."""
        if event.type == EventType.APPROVAL_PENDING:
            return
        if event.seq is None:
            error_message = f"Interaction event missing seq after reassignment (call_id={event.call_id})"
            logger.warning(
                f"Skipping interaction persistence: {error_message}",
                data={"call_id": event.call_id, "event_type": event.type.value},
            )
            _record_context_error(
                context,
                "ExecutionService.record_interaction_event (missing seq)",
                ValueError(error_message),
            )
            return
        conversation_id = context.conversation_id
        assert conversation_id is not None  # caller persists only with a present conversation_id
        root_call_id = context.root_call_id
        seq = event.seq

        async def _persist_interaction() -> None:
            kwargs: dict[str, Any] = {
                "conversation_id": conversation_id,
                "call_id": event.call_id,
                "root_call_id": root_call_id,
                "event_type": event.type.value,
                "payload": event.interaction_content,
                "seq": seq,
                "parent_call_id": event.call_id,
                "part_id": f"fg_interaction_{event.call_id}_{seq}",
            }
            if event.metadata is not None and event.metadata.additional_data is not None:
                kwargs["extra_metadata"] = event.metadata.additional_data
            await ExecutionService.record_interaction_event(**kwargs)

        fire_and_forget(
            _persist_interaction(),
            description="persist interaction event",
            on_error=lambda exc: _record_context_error(
                context, "ExecutionService.record_interaction_event (background)", exc
            ),
        )

    def _sub_agent_args_schema(self, provider_tool_name: str) -> type[BaseModel] | None:
        """Return the schema a sub-agent call is validated against before it is persisted.

        ``None`` for a plain tool, whose arguments persist as the model emitted
        them, and for an unknown name, which dispatch rejects.
        """
        tool_obj = self.tool_manager.get_tool(self.tool_manager.resolve_tool_name(provider_tool_name))
        if tool_obj is None or tool_obj.role != ExecutionType.SUB_AGENT:
            return None
        return tool_obj.args_schema

    def _prepare_tool_call(self, tool_call: dict[str, Any]) -> _PreparedToolCall:
        if not _is_well_formed_tool_call(tool_call):
            raise ValueError("Malformed tool call (missing id or function.name)")

        function = tool_call.get("function") or {}
        raw_tool_name = function.get("name")
        raw_tool_call_id = tool_call.get("id")
        raw_args = function.get("arguments", "")
        if not isinstance(raw_tool_name, str) or not isinstance(raw_tool_call_id, str):
            raise ValueError("Malformed tool call (missing id or function.name)")
        if not isinstance(raw_args, str):
            raise ValueError("Malformed tool call (function.arguments must be a string)")

        tool_name = self.tool_manager.resolve_tool_name(raw_tool_name)
        tool_obj, tool_call_signature, prior_result = self._resolve_tool_call_for_execution(
            tool_name=tool_name,
            raw_args=raw_args,
        )
        is_sub_agent = tool_obj is not None and tool_obj.role == ExecutionType.SUB_AGENT
        tool_args = parse_tool_input_to_args(
            tool_name=tool_name,
            raw_input=raw_args,
        )
        sub_agent_control_field_names = (
            getattr(tool_obj, "control_field_names", frozenset())
            if is_sub_agent and tool_obj is not None
            else frozenset()
        )
        if is_sub_agent and tool_obj is not None:
            try:
                tool_args = validate_pydantic_arguments_preserving_explicit_nulls(tool_obj.args_schema, tool_args)
            except ValidationError as exc:
                raise ValueError(f"Invalid sub-agent input for '{tool_name}': {exc}") from exc
            raw_args = json.dumps(tool_args, ensure_ascii=False)

        tool_blocking = (
            tool_args.get("blocking", True) if not is_sub_agent or "blocking" in sub_agent_control_field_names else True
        )
        if not isinstance(tool_blocking, bool):
            raise ValueError(f"Invalid 'blocking' value for '{tool_name}': expected boolean.")

        display_metadata = None
        effective_approval = None
        if tool_obj is not None:
            display_metadata = _get_call_display_metadata(tool_obj=tool_obj, tool_args=tool_args)
            effective_approval = apply_tool_approval_policy(
                tool_name,
                _get_effective_approval_config(self.tool_manager, tool_obj, tool_name),
                policy=get_tool_approval_policy(tool_name),
                declared_approval_config=getattr(tool_obj, "approval_config", None),
            )
            if not is_sub_agent:
                _require_tool_auth_policy(
                    tool_obj=tool_obj,
                    tool_name=tool_name,
                    tool_blocking=tool_blocking,
                )

        locked_arguments = (
            self.tool_manager.get_locked_arguments(tool_name) if tool_obj is not None and not is_sub_agent else {}
        )
        return _PreparedToolCall(
            locked_arguments=locked_arguments,
            tool_name=tool_name,
            tool_call_id=raw_tool_call_id,
            raw_args=raw_args,
            tool_args=tool_args,
            tool_obj=tool_obj,
            tool_call_signature=tool_call_signature,
            prior_result=prior_result,
            is_sub_agent=is_sub_agent,
            sub_agent_control_field_names=sub_agent_control_field_names,
            tool_blocking=tool_blocking,
            display_metadata=display_metadata,
            effective_approval=effective_approval,
        )

    async def _build_sub_agent_runner(
        self,
        batch: _ToolCallBatch,
        *,
        sub_agent: Any,
        tool_name: str,
        tool_call_id: str,
        raw_args: str,
        tool_args: dict[str, Any],
        sub_agent_control_field_names: frozenset[str],
        start_part_coro: Any | None,
        execution_part_started: bool,
        execution_started_at: datetime | None = None,
    ) -> tuple[
        Callable[[], Any],
        dict[str, Any],
        asyncio.Task[tuple[bool, list[tuple[str, BaseException]]]] | None,
    ]:
        """Resolve a sub-agent dispatch: in-process runner factory, background
        job ``extra_config`` payload, and the deferred setup task.

        Pulled out of ``_run_single_tool`` so that method has one runner-factory
        assignment site (no ``make_runner`` redeclaration) and a flatter body.
        """
        context = batch.context
        if context.depth >= MAX_SUB_AGENT_DEPTH:
            raise ValueError(
                f"Sub-agent depth limit ({MAX_SUB_AGENT_DEPTH}) exceeded — "
                f"possible recursive delegation cycle involving '{tool_name}'"
            )
        # Write the delegated query as a user part inside the sub-agent scope.
        delegated_query = sub_agent._extract_message_from_tool_input(raw_args)
        # Prior sub-agent memory comes only from finished invocations, so a
        # running same-named sibling (from this batch or an earlier turn) never
        # contributes. The parent tool batch's starting seq still bounds the
        # read so the current request, persisted concurrently, stays out of it.
        history_before_seq = batch.history_cutoff_seq

        # Read scoped history before recording the delegated query, except when
        # the in-memory root history proves first contact. Gather that read
        # with the independent seq reservation, but still create the setup task
        # only after the read succeeds so a read failure cannot leave sub-agent
        # scope rows for a dispatch that never ran. Blocking sub-agents still
        # await setup writes before their runner streams, preserving replay
        # integrity.
        seq_block, scoped_history = await asyncio.gather(
            self._reserve_child_seq_block(context),
            self._prepare_sub_agent_history(
                batch,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                history_before_seq=history_before_seq,
            ),
        )
        delegated_query_seq, child_initial_seq, child_seq_block_end = seq_block
        # A batch with no request context has no resolved memory consent, so the child runs with memory off.
        child_context = (batch.request_context or RuntimeContext(memory_enabled=False)).for_child_agent()
        await _apply_delegated_agent_memory(
            child_context,
            sub_agent=sub_agent,
            query=delegated_query,
            user_id=context.user_id,
            conversation_id=context.conversation_id,
        )
        archival_recall_metadata = build_archival_recall_metadata(
            child_context.archival_recall_items,
            owner_user_id=context.user_id,
        )
        # One instant serves the persisted delegated-query row, the live child
        # turn's ``<sent_at/>`` anchor, and the background job's copy of it, so
        # the child's first request and its scoped rebuild cannot disagree.
        # ``execution_started_at`` is absent on dispatches that start no
        # execution part; those still need a send time. A child of an
        # eval-environment run -- at any depth, since the child context carries
        # the environment -- reads the root turn's frozen conversation clock.
        delegated_query_started_at = (
            execution_started_at
            if execution_started_at is not None and child_context.eval_environment is None
            else eval_environment_now(child_context.eval_environment)
        )
        sub_agent_setup_task = self._start_sub_agent_setup_task(
            context=context,
            tool_call_id=tool_call_id,
            delegated_query=delegated_query,
            delegated_query_seq=delegated_query_seq,
            archival_recall_metadata=archival_recall_metadata,
            start_part_coro=start_part_coro,
            execution_part_started=execution_part_started,
            delegated_query_started_at=delegated_query_started_at,
        )

        # A parent's explicit run overrides remain available to delegated agents:
        # the child inherits the parent run's model, and its temperature unless
        # the tool call supplies one. The parent reasoning selector is never
        # inherited; the child runs with its own configured reasoning.
        tool_overrides = resolve_sub_agent_tool_overrides(tool_args, sub_agent_control_field_names)
        sa_model_override = batch.params.model
        sa_temperature = tool_overrides.temperature
        sa_temperature_override = sa_temperature if sa_temperature is not None else batch.params.temperature
        sa_voice_override = tool_overrides.voice
        sa_style_override = tool_overrides.style
        sa_verbosity_override = tool_overrides.verbosity

        logger.debug(
            f"Sub-agent '{tool_name}' resolved: model={sa_model_override}, "
            f"temperature={sa_temperature_override} (call_id={tool_call_id})"
        )

        blocking_dispatch_kwargs = {
            "message": raw_args,
            "call_id": tool_call_id,
            "parent_call_id": context.call_id,
            "root_call_id": context.root_call_id,
            "stream": context.stream,
            "verbose": context.verbose,
            "conversation_id": context.conversation_id,
            "message_id": context.message_id,
            "conversation_history": scoped_history,
            "initial_seq": child_initial_seq,
            "seq_block_end": child_seq_block_end,
            "model": sa_model_override,
            "temperature": sa_temperature_override,
            "max_tokens": batch.params.max_tokens,
            "top_p": batch.params.top_p,
            "frequency_penalty": batch.params.frequency_penalty,
            "presence_penalty": batch.params.presence_penalty,
            "show_reasoning": batch.params.show_reasoning,
            "voice": sa_voice_override,
            "style": sa_style_override,
            "verbosity": sa_verbosity_override,
            "completion_mode": tool_overrides.completion_mode,
            "request_context": child_context,
            "cancellation_token": context.cancellation_token,
            "persist_trace_phases": context.persist_trace_phases,
            "execution_started_at": execution_started_at,
            # The delegated-query row was written with this exact instant, so the
            # live child turn and its scoped rebuild render identical anchors.
            "user_turn_started_at": delegated_query_started_at,
            "skip_initial_pending_injection_check": True,
            "is_blocking_sub_agent": True,
            "depth": context.depth + 1,
        }
        # A background job is conversation-scoped; a blocking child without a
        # conversation never dispatches, so it carries no background task id.
        dispatch_request_context = (
            _background_child_context(
                child_context, task_id=_background_job_id(context, SUB_AGENT_ASYNC_JOB_ID_PREFIX, tool_call_id)
            )
            if context.conversation_id
            else child_context
        )
        dispatch_extra_config = {
            "request_context": dispatch_request_context.to_payload(),
            "scoped_history": scoped_history,
            "initial_seq": child_initial_seq,
            "seq_block_end": child_seq_block_end,
            "model": sa_model_override,
            "temperature": sa_temperature_override,
            "max_tokens": batch.params.max_tokens,
            "top_p": batch.params.top_p,
            "frequency_penalty": batch.params.frequency_penalty,
            "presence_penalty": batch.params.presence_penalty,
            "show_reasoning": batch.params.show_reasoning,
            "voice": sa_voice_override,
            "style": sa_style_override,
            "verbosity": sa_verbosity_override,
            "completion_mode": tool_overrides.completion_mode,
            "skip_initial_pending_injection_check": True,
            # The instant the delegated-query row records. The background worker
            # stamps the child's live turn from it, so a background delegation
            # renders the same anchor its scoped rebuild will.
            "user_turn_started_at": delegated_query_started_at.isoformat(),
            # A background sub-agent is a delegated execution; carry the child
            # depth so it never reconstructs at the conversation-root position.
            "depth": context.depth + 1,
        }

        def make_runner() -> Any:
            return sub_agent.execute_as_tool(**blocking_dispatch_kwargs)

        return make_runner, dispatch_extra_config, sub_agent_setup_task

    async def _filled_arguments(self, prepared: _PreparedToolCall, tool_args: dict[str, Any]) -> dict[str, Any]:
        """The locked and default values the framework fills into a plain tool call; none for a sub-agent."""
        if prepared.tool_obj is None or prepared.is_sub_agent:
            return {}
        return await framework_filled_arguments(prepared.tool_obj, tool_args, prepared.locked_arguments)

    async def _build_tool_runner(
        self,
        batch: _ToolCallBatch,
        *,
        tool_obj: Any,
        tool_name: str,
        tool_call_id: str,
        raw_args: str,
        locked_arguments: dict[str, Any],
        filled_arguments: dict[str, Any],
        execution_started_at: datetime | None = None,
    ) -> tuple[Callable[[], Any], dict[str, Any]]:
        """Resolve a plain-tool dispatch: in-process runner factory and the
        background job ``extra_config`` payload.

        Mirrors ``_build_sub_agent_runner`` so ``_run_single_tool`` has exactly
        one runner-factory assignment per branch and no nested setup logic.
        """
        context = batch.context
        result_model = context.active_model or batch.params.model
        runtime = build_tool_runtime_context(
            call_id=tool_call_id,
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            conversation_history=context.conversation_history,
            agent_id=self.agent_id,
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            cancellation_token=context.cancellation_token,
            request_context=batch.request_context,
            result_model=result_model,
            result_budget_tokens=tool_result_budget_tokens(result_model) if result_model is not None else None,
            consumed_seqs=batch.consumed_seqs,
            turn_budget_checkpoint=batch.turn_budget_checkpoint,
        )
        run_kwargs: dict[str, Any] = {
            "input": raw_args,
            "call_id": tool_call_id,
            "parent_call_id": context.call_id,
            "root_call_id": context.root_call_id,
            "stream": context.stream,
            "verbose": context.verbose,
            "conversation_id": context.conversation_id,
            "message_id": context.message_id,
            "conversation_history": context.conversation_history,
            "runtime": runtime,
            "cancellation_token": context.cancellation_token,
            "persist_trace_phases": context.persist_trace_phases,
            "execution_started_at": execution_started_at,
        }
        if context.conversation_id and context.persist_trace_phases:
            # The tool's own context persists its trace phases with its own
            # seqs, so it writes from a block it owns, never from 0.
            run_kwargs["initial_seq"], run_kwargs["seq_block_end"] = await reserve_owned_seq_block(
                context.conversation_id
            )
        if self.tool_manager.has_approval_override(tool_name):
            run_kwargs["approval_config_override"] = self.tool_manager.get_approval_override(tool_name)
        if self.tool_manager.has_execution_timeout_override(tool_name):
            run_kwargs["execution_timeout_override"] = self.tool_manager.get_execution_timeout_override(tool_name)
        if locked_arguments:
            run_kwargs["locked_arguments"] = locked_arguments
        # The values recorded for this call at dispatch are the ones it runs with, in process or in a worker.
        run_kwargs["filled_arguments"] = filled_arguments
        on_approved = self._build_tool_execution_recheck(tool_name)
        if on_approved is not None:
            run_kwargs["on_approved"] = on_approved
        execution_guard_context = self._build_tool_execution_guard(tool_name)
        if execution_guard_context is not None:
            run_kwargs["execution_guard"] = execution_guard_context
        dispatch_extra_config = {
            "tool_auth": tool_obj.auth,
            "tool_supports_async": tool_obj.supports_async,
            "filled_arguments": filled_arguments,
        }

        def make_runner() -> Any:
            return tool_obj.run(**run_kwargs)

        return make_runner, dispatch_extra_config

    async def _run_single_tool(
        self,
        tool_call: dict[str, Any],
        batch: _ToolCallBatch,
    ) -> None:
        """Execute a single tool call, emitting events to ``batch.event_queue``."""
        check_current_root_turn()
        context = batch.context
        raw_tool_name = (tool_call.get("function") or {}).get("name")
        raw_tool_call_id = tool_call.get("id")
        tool_name = raw_tool_name if isinstance(raw_tool_name, str) and raw_tool_name.strip() else None
        tool_call_id = raw_tool_call_id if isinstance(raw_tool_call_id, str) and raw_tool_call_id.strip() else None
        raw_args = (tool_call.get("function") or {}).get("arguments", "")
        tool_args: dict[str, Any] = {}
        final_result: Any = None
        runner = None
        runner_start_phase: TracePhase | None = None
        tool_result_finalize_phase: TracePhase | None = None
        tool_obj: Any = None
        is_sub_agent = False
        display_metadata: dict[str, Any] | None = None
        tool_request_seq: int | None = None
        terminal_part_seq: int | None = None
        cached_summary: dict | None = None
        tool_blocking: bool = True
        tool_start_time = time.perf_counter()
        tool_llmobs_handle = None
        tool_llmobs_tags: dict[str, str] = {}
        terminal_outcome: str | None = None
        execution_part_started = False
        _start_part_coro = None
        sub_agent_setup_task: asyncio.Task[tuple[bool, list[tuple[str, BaseException]]]] | None = None
        terminal_error_emitted = False
        terminal_event_seen = False
        terminal_end_seen = False
        terminal_error_seen = False
        effective_approval = None
        runner_consumption_result: _RunnerConsumptionResult | None = None
        tool_result_ready_time: float | None = None
        result_cache_duration_ms: int | None = None
        execution_started_at: datetime | None = None
        tool_call_signature: tuple[str, str] | None = None
        emit_synthetic_terminal_progress = False

        async def _emit_terminal_error_once(event: Event) -> None:
            # A single call_id must yield at most one terminal ERROR. Both the
            # ``except Exception`` handler and the outbox-failure path (reached via
            # the ``finally`` after that same handler) can fire for one tool, which
            # would otherwise strand the client with two competing terminals.
            nonlocal terminal_error_emitted
            if terminal_error_emitted:
                return
            terminal_error_emitted = True
            await batch.event_queue.put(event)

        def _record_batch_persistence_error(operation: str, exc: BaseException) -> ToolExecutionPersistenceError:
            error = ToolExecutionPersistenceError(tool_call_id or context.call_id, operation)
            error.__cause__ = exc
            if batch.persistence_error is None:
                batch.persistence_error = error
            return error

        async def _await_sub_agent_setup(*, raise_on_error: bool = False) -> None:
            nonlocal execution_part_started, _start_part_coro, sub_agent_setup_task
            if sub_agent_setup_task is None:
                return
            setup_errors: list[tuple[str, BaseException]] = []
            try:
                setup_start_ok, setup_errors = await sub_agent_setup_task
                execution_part_started = execution_part_started or setup_start_ok
                for operation, error in setup_errors:
                    _record_context_error(context, operation, error)
            except Exception as e:  # noqa: BLE001 — setup writes must not wedge queue finalization
                _record_context_error(context, "sub-agent deferred DB setup", e)
                setup_errors = [("sub-agent deferred DB setup", e)]
            finally:
                sub_agent_setup_task = None
                _start_part_coro = None
            if setup_errors:
                _record_batch_persistence_error(setup_errors[0][0], setup_errors[0][1])
            if setup_errors and raise_on_error:
                raise SubAgentSetupPersistenceError([operation for operation, _error in setup_errors]) from (
                    setup_errors[0][1]
                )

        async def _handle_sub_agent_approval_if_needed() -> Event | None:
            if not (is_sub_agent and tool_obj is not None and effective_approval and effective_approval.enabled):
                return None
            async for approval_event in handle_executable_approval_workflow(
                tool_id=getattr(tool_obj, "id", tool_name),
                tool_name=tool_name,
                arguments=tool_args,
                description=getattr(tool_obj, "description", None),
                approval_config=effective_approval,
                context=context,
                agent_name=self.agent_name,
                interactive=ToolRuntimeSnapshot.from_request_context(batch.request_context).client.interactive,
                display_metadata=display_metadata,
                validate_modified_arguments=lambda updated: _validate_sub_agent_modified_arguments(
                    tool_obj,
                    tool_name,
                    updated,
                ),
                on_approved=self._build_sub_agent_execution_recheck(self._require_sub_agent_id(tool_obj, tool_name)),
                call_id=tool_call_id,
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                unattended=batch.request_context is not None and batch.request_context.automated,
            ):
                if context.conversation_id:
                    self._persist_foreground_interaction(approval_event, context)
                await batch.event_queue.put(approval_event)
                terminal_event = approval_terminal_event_from_event(
                    approval_event,
                    call_id=tool_call_id,
                    parent_call_id=context.call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                    seq=context.next_seq(),
                )
                if terminal_event is not None:
                    return terminal_event
            return None

        async def _await_tool_start(*, raise_on_error: bool = False) -> None:
            nonlocal execution_part_started, _start_part_coro
            if _start_part_coro is None:
                return
            try:
                await _start_part_coro
                execution_part_started = True
            except Exception as e:  # noqa: BLE001 — raised here or by the batch once every task settles
                _record_context_error(context, "ExecutionService.start_execution_part", e)
                error = _record_batch_persistence_error("ExecutionService.start_execution_part", e)
                if raise_on_error:
                    raise error from e
            finally:
                _start_part_coro = None

        def _emit_trace_phase(event: Event) -> None:
            with contextlib.suppress(asyncio.QueueFull):
                batch.event_queue.put_nowait(event)
            if event.type == EventType.END:
                queue_trace_phase_persistence(context, event)

        def _start_tool_result_finalize_phase() -> None:
            nonlocal tool_result_finalize_phase
            if (
                batch.trace_parent_call_id is None
                or tool_result_finalize_phase is not None
                or tool_result_ready_time is None
            ):
                return
            tool_result_finalize_phase = TracePhase.start(
                context,
                "finalize_tool_result",
                "Finalize tool result",
                parent_call_id=tool_call_id,
                input_data={"tool_name": tool_name, "tool_call_id": tool_call_id},
            )
            _emit_trace_phase(tool_result_finalize_phase.start_event())

        async def _record_interrupted_tool_result(outcome: str) -> None:
            nonlocal final_result, terminal_end_seen, terminal_event_seen, terminal_outcome, terminal_part_seq

            already_emitted_terminal = terminal_event_seen or (
                runner_consumption_result is not None and runner_consumption_result.terminal_event_seen
            )
            if already_emitted_terminal:
                return
            safe_call_id = tool_call_id or context.call_id
            terminal_outcome = outcome
            final_result = _interrupted_tool_result(outcome)
            terminal_event_seen = True
            terminal_end_seen = True
            terminal_part_seq = context.next_seq()
            await batch.event_queue.put(
                Event.end(
                    call_id=safe_call_id,
                    result=final_result,
                    parent_call_id=context.call_id,
                    root_call_id=context.root_call_id,
                    metadata=(context.metadata or EventMetadata(content_type="json"))
                    .with_content_type("json")
                    .with_terminal_outcome(outcome, execution_status=final_result["status"]),
                    seq=terminal_part_seq,
                )
            )

        async def _finalize_tool_result() -> None:
            nonlocal cached_summary, result_cache_duration_ms, tool_result_finalize_phase

            empty_output_marker = terminal_end_seen and final_result is None
            dispatch_outcome = _normalize_terminal_tool_dispatch_outcome(
                tool_name=tool_name,
                result=final_result,
                is_sub_agent=is_sub_agent,
                terminal_event_seen=terminal_event_seen,
                terminal_end_seen=terminal_end_seen,
                terminal_error_seen=terminal_error_seen,
                terminal_outcome=terminal_outcome,
                terminal_part_seq=terminal_part_seq,
            )
            # Mark an already-settled failure before any cache, setup, or
            # persistence await can be interrupted by cancellation.
            _mark_failed_tool_llmobs_span(tool_llmobs_handle, dispatch_outcome)

            finalize_error: BaseException | None = None
            try:
                _start_tool_result_finalize_phase()

                cached_summary = None
                if tool_call_id:
                    batch.tool_results[tool_call_id] = dispatch_outcome.to_batch_tool_result(
                        tool_name=tool_name,
                        retrieval_source=_response_part_type_for_dispatch(is_sub_agent),
                        cached_summary=None,
                    )
                cache_mode = getattr(tool_obj, "cache", "never") if tool_obj is not None else "never"
                if (
                    dispatch_outcome.kind == "completed"
                    and isinstance(dispatch_outcome.llm_result, dict)
                    and not empty_output_marker
                    and tool_name is not None
                    and tool_call_id is not None
                    and cache_mode != "never"
                    and saved_mock is None
                ):
                    cached_summary, result_cache_duration_ms = await _cache_tool_result(
                        dispatch_outcome.llm_result,
                        tool_name=tool_name,
                        tool_call_id=tool_call_id,
                        conversation_id=context.conversation_id,
                        mode=cache_mode,
                        context=context,
                        event_queue=batch.event_queue,
                        parent_call_id=tool_result_finalize_phase.call_id if tool_result_finalize_phase else None,
                    )
                    batch.tool_results[tool_call_id] = dispatch_outcome.to_batch_tool_result(
                        tool_name=tool_name,
                        retrieval_source=_response_part_type_for_dispatch(is_sub_agent),
                        cached_summary=cached_summary,
                    )

                # Synthetic progress is a live projection of the execution terminal,
                # not of the later durability attempt. Preserve the public SSE order:
                # a completed tool may subsequently emit ToolPersistenceError while
                # its LLM-visible result is replaced below.
                if emit_synthetic_terminal_progress and tool_call_id:
                    progress_phase, progress_status = dispatch_outcome.progress_projection
                    await batch.event_queue.put(
                        _synthetic_progress_event(
                            context=context,
                            tool_call_id=tool_call_id,
                            tool_name=tool_name or "<unknown>",
                            phase=progress_phase,
                            status=progress_status,
                            display_metadata=display_metadata,
                        )
                    )

                await _await_sub_agent_setup()
                await _await_tool_start()

                if context.conversation_id and tool_call_id and execution_part_started:
                    try:
                        if not dispatch_outcome.is_background_pending:
                            if dispatch_outcome.terminal_part_seq is None:
                                dispatch_outcome = dispatch_outcome.with_terminal_part_seq(context.next_seq())
                            if tool_call_id in batch.tool_request_part_seqs:
                                batch.tool_response_part_seqs[tool_call_id] = cast(
                                    int, dispatch_outcome.terminal_part_seq
                                )
                            tool_timing_ms: dict[str, int | bool] = {
                                "before_result_cache": int(
                                    ((tool_result_ready_time or time.perf_counter()) - tool_start_time) * 1000
                                ),
                                "total_before_persistence": int((time.perf_counter() - tool_start_time) * 1000),
                            }
                            if result_cache_duration_ms is not None:
                                tool_timing_ms["result_cache"] = result_cache_duration_ms
                                tool_timing_ms["result_cache_written"] = cached_summary is not None
                            # The same instant ``total_before_persistence`` measures
                            # to, in wall clock. Sent so the row's ``completed_at``
                            # is when the tool finished rather than when the outbox
                            # worker got round to applying the write.
                            tool_completed_at = utc_now_naive()
                            cached_meta: dict[str, Any] = {
                                "tool_timing_ms": tool_timing_ms,
                                "terminal_event_seq": dispatch_outcome.terminal_part_seq,
                                **tool_result_storage_metadata(dispatch_outcome.llm_result),
                            }
                            if dispatch_outcome.artifact_private_result:
                                from framework.artifacts.child_drafts import ARTIFACT_PRIVATE_RESULT_METADATA_KEY

                                cached_meta[ARTIFACT_PRIVATE_RESULT_METADATA_KEY] = True
                            if dispatch_outcome.terminal_outcome is not None:
                                cached_meta["terminal_outcome"] = dispatch_outcome.terminal_outcome
                            if runner_consumption_result is not None and runner_consumption_result.models_used:
                                cached_meta["models_used"] = runner_consumption_result.models_used
                                if runner_consumption_result.reasoning_effort is not None:
                                    cached_meta["primary_reasoning_effort"] = runner_consumption_result.reasoning_effort
                            if cached_summary is not None:
                                cached_meta[CACHED_TOOL_RESULT_KEY] = cached_summary
                            # Outbox the write so it survives a process kill between
                            # tool completion and DB commit. Keep the live seq only
                            # as replay metadata. ``complete_execution_part_atomic``
                            # allocates the response row's storage seq at apply time,
                            # avoiding collisions with intervening durable writes.
                            completion_payload: dict[str, Any] = {
                                "part_id": build_execution_part_id(context.conversation_id, tool_call_id),
                                "output_data": (
                                    # A cached declared dataset's tool_response part is the durable
                                    # source ref views bind to, so it keeps every row instead of the
                                    # client-bounded preview; history replays the cached profile.
                                    _tool_persistence_output_data(
                                        get_full_tool_result(dispatch_outcome.llm_result),
                                        is_sub_agent=is_sub_agent,
                                    )
                                    if cached_summary is not None
                                    and "cache_id" in cached_summary
                                    and tool_name is not None
                                    and dataset_declaration(tool_name) is not None
                                    else dispatch_outcome.persistence_output_data
                                ),
                                "error_info": dispatch_outcome.persistence_error_info,
                                "status": dispatch_outcome.persistence_status,
                                "extra_metadata": cached_meta,
                                "completed_at": tool_completed_at.isoformat(),
                            }
                            if is_sub_agent and dispatch_outcome.persistence_status in {"failed", "cancelled"}:
                                # The stopped sub-agent's background descendants stop with it.
                                completion_payload["descendant_cancellation"] = {
                                    "conversation_id": context.conversation_id,
                                    "parent_call_id": tool_call_id,
                                    "user_id": get_user_id(),
                                }
                            outbox_started_at = time.perf_counter()
                            try:
                                await enqueue_outbox(HANDLER_COMPLETE_EXECUTION_PART, completion_payload)
                            finally:
                                record_outbox_enqueue_duration_metric(
                                    context,
                                    handler_name=HANDLER_COMPLETE_EXECUTION_PART,
                                    started_at=outbox_started_at,
                                )
                    except Exception as e:  # noqa: BLE001 — must not stall the event-queue drain
                        # enqueue_outbox does a synchronous INSERT; letting a
                        # SQLAlchemy/asyncpg error escape would skip tool-task
                        # completion and wedge execute() until its outer timeout.
                        # Settle this task, then the batch raises the failure once
                        # every sibling has settled.
                        finalize_error = e
                        _record_context_error(context, "ExecutionService.complete_execution_part", e)
                        _record_batch_persistence_error("ExecutionService.complete_execution_part", e)
                        if tool_call_id:
                            original_tool_result_data = dispatch_outcome.to_batch_tool_result(
                                tool_name=tool_name,
                                retrieval_source=_response_part_type_for_dispatch(is_sub_agent),
                                cached_summary=cached_summary,
                            )
                            _remember_failed_tool_call(
                                self._failed_tool_call_results,
                                tool_call_id=tool_call_id,
                                tool_name=tool_name,
                                tool_call_signature=tool_call_signature,
                                tool_result_data=original_tool_result_data,
                            )
                            persistence_error = {
                                "error_message": (
                                    "Tool result persistence failed; the tool output was not made available "
                                    "to the agent because it could not be durably recorded."
                                ),
                                "error_type": "ToolPersistenceError",
                                "persistence_op": "ExecutionService.complete_execution_part",
                                "original_error_type": redact_text(type(e).__name__, max_chars=256),
                                "original_error_message": redact_text(str(e)),
                            }
                            dispatch_outcome = dispatch_outcome.replaced_by_persistence_failure(persistence_error)
                            _mark_failed_tool_llmobs_span(tool_llmobs_handle, dispatch_outcome)
                            cached_summary = None
                            batch.tool_results[tool_call_id] = dispatch_outcome.to_batch_tool_result(
                                tool_name=tool_name,
                                retrieval_source=_response_part_type_for_dispatch(is_sub_agent),
                                cached_summary=None,
                            )
                            await _emit_terminal_error_once(
                                Event.error(
                                    call_id=tool_call_id,
                                    error_message=persistence_error["error_message"],
                                    error_type=persistence_error["error_type"],
                                    parent_call_id=context.call_id,
                                    root_call_id=context.root_call_id,
                                    metadata=context.metadata,
                                    seq=context.next_seq(),
                                )
                            )

                final_tool_result_data: dict[str, Any] = {}
                if tool_call_id:
                    final_tool_result_data = dispatch_outcome.to_batch_tool_result(
                        tool_name=tool_name,
                        retrieval_source=_response_part_type_for_dispatch(is_sub_agent),
                        cached_summary=cached_summary,
                    )
                    batch.tool_results[tool_call_id] = final_tool_result_data

                if tool_llmobs_handle is not None:
                    try:
                        annotate_llmobs_span(
                            span=tool_llmobs_handle.span,
                            output_data=sanitize_llmobs_value(
                                {
                                    "status": dispatch_outcome.kind,
                                    "result": dispatch_outcome.persistence_output_data,
                                    "error": dispatch_outcome.persistence_error_info,
                                    "tool_call_id": tool_call_id,
                                    "tool_name": tool_name,
                                }
                            ),
                            metrics={"duration_ms": (time.perf_counter() - tool_start_time) * 1000},
                            tags={**tool_llmobs_tags, "status": dispatch_outcome.kind},
                        )
                    except Exception as _llmobs_err:  # noqa: BLE001 — observability must never crash the tool path
                        logger.warning(f"LLMObs output annotation failed for tool '{tool_name}': {_llmobs_err}")
                    try:
                        tool_llmobs_handle.close()
                    except Exception as _llmobs_err:  # noqa: BLE001 — observability must never wedge tool completion
                        logger.warning(f"LLMObs span close failed for tool '{tool_name}': {_llmobs_err}")

                if tool_call_signature is not None:
                    _remember_failed_tool_call(
                        self._failed_tool_call_results,
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        tool_call_signature=tool_call_signature,
                        tool_result_data=final_tool_result_data,
                    )
            except BaseException as exc:
                finalize_error = exc
                if not isinstance(exc, (OperationCancelled, asyncio.CancelledError, GeneratorExit)):
                    mark_llmobs_span_error(
                        span=tool_llmobs_handle.span if tool_llmobs_handle is not None else None,
                        error_type=str(getattr(exc, "error_type", None) or type(exc).__name__),
                        error_message=str(getattr(exc, "error_message", None) or str(exc)),
                    )
                if tool_llmobs_handle is not None:
                    with contextlib.suppress(Exception):
                        tool_llmobs_handle.close()
                raise
            finally:
                if tool_result_finalize_phase is not None:
                    finalize_end = tool_result_finalize_phase.end_event(
                        context,
                        result={"status": dispatch_outcome.kind},
                        success=finalize_error is None,
                        error_type=type(finalize_error).__name__ if finalize_error else None,
                        error_message=str(finalize_error) if finalize_error else None,
                    )
                    _emit_trace_phase(finalize_end)
                    tool_result_finalize_phase = None

        try:
            prepared = self._prepare_tool_call(tool_call)
            tool_name = prepared.tool_name
            if tool_name == "wait_for_event" and batch.expected_tools != 1:
                raise ValueError("wait_for_event must be the only tool call in its turn")
            tool_call_id = prepared.tool_call_id
            raw_args = prepared.raw_args
            # Validate reserved citation references before start rows, approval,
            # queued payloads or effects. The model's raw call/history stays owned.
            tool_args = expand_citation_arguments(prepared.tool_args, batch.citation_invocation)
            if tool_args != prepared.tool_args:
                raw_args = serialize_tool_call_arguments(tool_args)
            tool_obj = prepared.tool_obj
            tool_call_signature = prepared.tool_call_signature
            prior_result = prepared.prior_result
            locked_arguments = prepared.locked_arguments
            filled_arguments = await self._filled_arguments(prepared, tool_args)
            is_sub_agent = prepared.is_sub_agent
            sub_agent_control_field_names = prepared.sub_agent_control_field_names
            tool_blocking = prepared.tool_blocking
            display_metadata = prepared.display_metadata
            effective_approval = prepared.effective_approval

            _llmobs_span_kind = "agent" if is_sub_agent else "tool"
            _llmobs_exec_role = "sub_agent" if is_sub_agent else "tool"
            tool_llmobs_tags = build_llmobs_context_tags(
                context,
                executable_name=tool_name,
                executable_role=_llmobs_exec_role,
                request_context=batch.request_context,
            )
            tool_llmobs_handle = start_llmobs_span(
                _llmobs_span_kind,
                name=tool_name,
                ml_app=resolve_ml_app(self.agent_name),
                session_id=context.conversation_id or context.root_call_id or context.call_id,
                tags=tool_llmobs_tags,
            )

            try:
                annotate_llmobs_span(
                    span=tool_llmobs_handle.span,
                    input_data=sanitize_llmobs_value(
                        {
                            "tool_call_id": tool_call_id,
                            "tool_name": tool_name,
                            "blocking": tool_blocking,
                            "arguments": tool_args,
                            "raw_arguments": {"length": len(raw_args), "present": bool(raw_args)},
                            "conversation_id": context.conversation_id,
                            "message_id": context.message_id,
                            "tenant_id": context.tenant_id,
                            "user_id": context.user_id,
                        }
                    ),
                    tags={**tool_llmobs_tags, "tool.blocking": str(tool_blocking).lower()},
                )
            except Exception as _llmobs_err:  # noqa: BLE001 — observability must never crash the tool path
                logger.warning(f"LLMObs input annotation failed for tool '{tool_name}': {_llmobs_err}")

            # Resolve sub-agent-vs-tool dispatch constants once. The non-blocking
            # start event surfaces ``require_approval`` for approval-gated
            # executables; tools and sub-agents gate execution in the worker.
            from framework.evals.tool_behavior import find_tool_mock

            saved_mock = (
                find_tool_mock(
                    batch.request_context.eval_tool_mocks if batch.request_context is not None else [], tool_obj
                )
                if tool_obj is not None and not is_sub_agent
                else None
            )
            dispatch_extra_additional_data: dict[str, Any] | None = {"mocked": True} if saved_mock is not None else None
            if (
                not tool_blocking
                and tool_obj is not None
                and effective_approval
                and effective_approval.enabled
                and saved_mock is None
            ):
                dispatch_extra_additional_data = {"require_approval": True}
            dispatch = _DispatchDescriptor(
                role="sub_agent" if is_sub_agent else "tool",
                job_id_prefix=SUB_AGENT_ASYNC_JOB_ID_PREFIX if is_sub_agent else TOOL_ASYNC_JOB_ID_PREFIX,
                operation="sub_agent_async" if is_sub_agent else "tool_async",
                extra_additional_data=dispatch_extra_additional_data,
            )

            # Resume a non-blocking job already on the job store before writing
            # any execution rows, so a replayed turn does not duplicate the
            # request row or the delegated-query row.
            if not tool_blocking and tool_obj is not None:
                existing_result = await self._resume_existing_non_blocking(
                    batch,
                    role=dispatch.role,
                    job_id_prefix=dispatch.job_id_prefix,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    filled_arguments=filled_arguments,
                    display_metadata=display_metadata,
                    extra_additional_data=dispatch.extra_additional_data,
                )
                if existing_result is not None:
                    final_result = existing_result
                    return

            # Record execution start in database
            if context.conversation_id:
                try:
                    tool_request_seq = context.next_seq()
                    batch.tool_request_part_seqs[tool_call_id] = tool_request_seq
                    part_type = _request_part_type_for_dispatch(is_sub_agent)
                    request_extra_metadata = _tool_request_extra_metadata(
                        batch, tool_call, tool_call_id, saved_mock, filled_arguments
                    )
                    execution_started_at = utc_now_aware()
                    _start_part_coro = asyncio.create_task(
                        ExecutionService.start_execution_part(
                            call_id=tool_call_id,
                            conversation_id=context.conversation_id,
                            tool_name=tool_name,
                            part_type=part_type,
                            input_data=tool_args,
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            display_metadata=display_metadata,
                            seq=tool_request_seq,
                            status="queued" if not tool_blocking else "running",
                            extra_metadata=request_extra_metadata,
                        ),
                        name=f"start_execution_part_{tool_call_id}",
                    )
                except Exception as e:  # noqa: BLE001 — recorded, then dispatch fails closed
                    _record_context_error(context, "ExecutionService.start_execution_part", e)
                    raise

            if prior_result is not None:
                final_result, terminal_part_seq = await _record_repeated_failed_tool_call(
                    batch=batch,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    prior_result=prior_result,
                )
                terminal_event_seen = True
                terminal_error_seen = True
                return

            eval_environment = batch.request_context.eval_environment if batch.request_context is not None else None
            if eval_environment is not None:
                require_eval_environment_tool_available(
                    eval_environment=eval_environment,
                    tool_name=tool_name,
                    arguments=tool_args,
                )

            if is_sub_agent and self._require_sub_agent_id(tool_obj, tool_name) in batch.unavailable_sub_agent_ids:
                raise self._unavailable_sub_agent_error(tool_name, batch.unavailable_sub_agent_ids)

            # Check for cancellation before executing the tool
            if context.cancellation_token and context.cancellation_token.is_set():
                raise OperationCancelled(tool_call_id, cancellation_token=context.cancellation_token)

            # The durable request row is the dispatch boundary (a failed-turn
            # retry reads it to know an action may have run), so no tool or
            # sub-agent, blocking or background, starts until it is written.
            if context.conversation_id:
                if _start_part_coro is not None and batch.trace_parent_call_id is not None:
                    async with _dispatch_child_phase(
                        context=context,
                        parent_call_id=batch.trace_parent_call_id,
                        emit=_emit_trace_phase,
                        name="start_execution_part",
                        label="Start execution part",
                        input_data={"tool_name": tool_name, "tool_call_id": tool_call_id},
                    ):
                        await _await_tool_start(raise_on_error=True)
                else:
                    await _await_tool_start(raise_on_error=True)

            sub_agent_approval_terminal_event = None
            if tool_blocking and is_sub_agent:
                sub_agent_approval_terminal_event = await _handle_sub_agent_approval_if_needed()
                if "blocking" in sub_agent_control_field_names:
                    tool_args["blocking"] = tool_blocking
                raw_args = json.dumps(tool_args, ensure_ascii=False)
                if sub_agent_approval_terminal_event is not None:
                    final_result = sub_agent_approval_terminal_event.content.get("result")
                    terminal_event_seen = True
                    terminal_end_seen = True
                    terminal_part_seq = sub_agent_approval_terminal_event.seq
                    terminal_outcome = (
                        (sub_agent_approval_terminal_event.metadata.additional_data or {}).get("terminal_outcome")
                        if sub_agent_approval_terminal_event.metadata is not None
                        else None
                    )
                    await batch.event_queue.put(sub_agent_approval_terminal_event)

            # Sub-agents share the tool_manager registry; dispatch through their
            # own runner so lifecycle emission is single-sourced. Each branch
            # yields one ``make_runner`` factory and one background-job
            # ``extra_config`` payload, then a single non-blocking dispatch path
            # and a single in-process runner path consume them below.
            if is_sub_agent and sub_agent_approval_terminal_event is None:
                setup_phase_events: list[Event] = []
                try:
                    async with _dispatch_child_phase(
                        context=context,
                        parent_call_id=batch.trace_parent_call_id,
                        emit=setup_phase_events.append,
                        name="prepare_sub_agent",
                        label="Prepare sub-agent",
                        input_data={"tool_name": tool_name, "tool_call_id": tool_call_id},
                    ) as setup_span:
                        make_runner, dispatch_extra_config, sub_agent_setup_task = await self._build_sub_agent_runner(
                            batch,
                            sub_agent=tool_obj,
                            tool_name=tool_name,
                            tool_call_id=tool_call_id,
                            raw_args=raw_args,
                            tool_args=tool_args,
                            sub_agent_control_field_names=sub_agent_control_field_names,
                            start_part_coro=_start_part_coro,
                            execution_part_started=execution_part_started,
                            execution_started_at=execution_started_at,
                        )
                        setup_span.result["history_message_count"] = len(
                            dispatch_extra_config.get("scoped_history", [])
                        )
                        await _await_sub_agent_setup(raise_on_error=True)
                finally:
                    for setup_phase_event in setup_phase_events:
                        with contextlib.suppress(asyncio.QueueFull):
                            batch.event_queue.put_nowait(setup_phase_event)
                if effective_approval and effective_approval.enabled:
                    dispatch_extra_config["approval_config"] = effective_approval.model_dump(mode="json")
            elif not is_sub_agent and tool_obj is not None:
                make_runner, dispatch_extra_config = await self._build_tool_runner(
                    batch,
                    tool_obj=tool_obj,
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    raw_args=raw_args,
                    locked_arguments=locked_arguments,
                    filled_arguments=filled_arguments,
                    execution_started_at=execution_started_at,
                )
            elif sub_agent_approval_terminal_event is None:
                raise ValueError(f"Unknown tool or sub-agent: {tool_name}")

            if sub_agent_approval_terminal_event is None and not tool_blocking:
                if is_sub_agent:
                    logger.info(
                        f"Dispatching non-blocking sub-agent '{tool_name}' "
                        f"(call_id={tool_call_id}, depth={context.depth})",
                        data={
                            "tool_name": tool_name,
                            "call_id": tool_call_id,
                            "depth": context.depth,
                        },
                    )
                final_result = await self._dispatch_non_blocking(
                    batch,
                    role=dispatch.role,
                    job_id_prefix=dispatch.job_id_prefix,
                    operation=dispatch.operation,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    filled_arguments=filled_arguments,
                    raw_args=raw_args,
                    display_metadata=display_metadata,
                    extra_config=dispatch_extra_config,
                    extra_additional_data=dispatch.extra_additional_data,
                )
                return

            # Blocking: build the in-process runner. Sub-agent setup writes were
            # awaited while preparing the runner, before it can stream.
            runner = None if sub_agent_approval_terminal_event is not None else make_runner()
            if runner is not None:
                from config.settings import DEFAULT_TOOL_TIMEOUT

                _event_timeout = (
                    _execution_timeout_seconds(self.tool_manager, tool_name, tool_obj, float(DEFAULT_TOOL_TIMEOUT)) + 30
                )
                emit_synthetic_progress = not context.verbose and not _has_declared_progress(
                    tool_obj,
                    is_sub_agent=is_sub_agent,
                )
                consume_kwargs = {
                    "runner": runner,
                    "context": context,
                    "event_queue": batch.event_queue,
                    "tool_obj": tool_obj,
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    "is_sub_agent": is_sub_agent,
                    "display_metadata": display_metadata,
                    "emit_synthetic_progress": emit_synthetic_progress,
                    "event_timeout": _event_timeout,
                    "persist_foreground_interaction": self._persist_foreground_interaction,
                    "tool_request_seq": tool_request_seq,
                }
                if is_sub_agent and batch.trace_parent_call_id is not None:
                    runner_start_phase = TracePhase.start(
                        context,
                        "start_sub_agent_execution",
                        "Start sub-agent execution",
                        input_data={"tool_name": tool_name, "tool_call_id": tool_call_id},
                        parent_call_id=batch.trace_parent_call_id,
                    )
                    _emit_trace_phase(runner_start_phase.start_event())
                    consume_kwargs["runner_start_phase"] = runner_start_phase
                if is_sub_agent:
                    child_id = self._require_sub_agent_id(tool_obj, tool_name)
                    execution_guard_context = self._build_sub_agent_execution_guard(child_id)
                    if execution_guard_context is None:
                        runner_consumption_result = await _consume_runner_events(**consume_kwargs)
                    else:
                        async with execution_guard_context:
                            runner_consumption_result = await _consume_runner_events(**consume_kwargs)
                else:
                    runner_consumption_result = await _consume_runner_events(**consume_kwargs)
                final_result = runner_consumption_result.final_result
                terminal_part_seq = runner_consumption_result.terminal_part_seq
                terminal_event_seen = runner_consumption_result.terminal_event_seen
                terminal_end_seen = runner_consumption_result.terminal_end_seen
                terminal_error_seen = runner_consumption_result.terminal_error_seen
                terminal_outcome = runner_consumption_result.terminal_outcome
                if runner_consumption_result.terminal_error_forwarded:
                    terminal_error_emitted = True
                emit_synthetic_terminal_progress = emit_synthetic_progress

            tool_result_ready_time = time.perf_counter()

        except DelegationParked as exc:
            if (
                tool_name != "wait_for_event"
                or batch.expected_tools != 1
                or batch.request_context is None
                or batch.request_context.background_task_id != exc.task_id
            ):
                raise RuntimeError("Delegation park does not match the current native wait") from exc
            batch.parked = exc

        except OperationCancelled as exc:
            await _record_interrupted_tool_result(exc.terminal_outcome)
            return

        except Exception as e:  # noqa: BLE001 — top-level task handler, must record all errors
            tool_result_ready_time = time.perf_counter()
            safe_call_id = tool_call_id or context.call_id
            error_terminal_outcome = (
                TERMINAL_OUTCOME_EXECUTION_TIMEOUT
                if isinstance(e, (asyncio.TimeoutError, TimeoutError)) or getattr(e, "error_type", None) == "TIMEOUT"
                else None
            )

            error_result: dict[str, Any] = {
                "error_message": redact_text(_exception_message(e)),
                "error_type": redact_text(getattr(e, "error_type", type(e).__name__), max_chars=256),
            }
            safe_mcp_details: dict[str, Any] | None = None
            if error_result["error_type"] in {
                "MCP_AUTH_REQUIRED",
                "MCP_REAUTH_REQUIRED",
                "MCP_INTERACTIVE_AUTH_REQUIRED",
            }:
                raw_details = getattr(e, "details", None)
                if isinstance(raw_details, dict):
                    allowed_keys = {
                        "auth_type",
                        "credential_scope",
                        "reason",
                        "resume_safe",
                        "server_id",
                        "server_name",
                        "server_display_name",
                    }
                    safe_mcp_details = {
                        key: value
                        for key, value in raw_details.items()
                        if key in allowed_keys and isinstance(value, (str, bool))
                    }
                    if safe_mcp_details:
                        error_result["details"] = safe_mcp_details
            if error_terminal_outcome is not None:
                error_result["terminal_outcome"] = error_terminal_outcome

            if (retryable := getattr(e, "is_retryable", None)) is not None:
                error_result["retryable"] = retryable
            final_result = error_result
            terminal_outcome = error_terminal_outcome
            terminal_error_seen = True
            terminal_event_seen = True

            if tool_call_id and not context.verbose and not _has_declared_progress(tool_obj, is_sub_agent=is_sub_agent):
                emit_synthetic_terminal_progress = True

            terminal_part_seq = context.next_seq()
            error_event = Event.error(
                call_id=safe_call_id,
                error_message=error_result["error_message"],
                error_type=error_result["error_type"],
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                metadata=(
                    (context.metadata or EventMetadata(content_type="json")).with_terminal_outcome(
                        error_terminal_outcome,
                        execution_status="failed",
                    )
                    if error_terminal_outcome is not None
                    else context.metadata
                ),
                seq=terminal_part_seq,
                details=safe_mcp_details,
            )
            await _emit_terminal_error_once(error_event)

        except asyncio.CancelledError:
            if context.cancellation_token and context.cancellation_token.is_set():
                await _record_interrupted_tool_result(cancelled_outcome(context.cancellation_token))
                return
            raise

        finally:
            if batch.parked is not None:
                # Its request remains open until the same job resumes from the
                # persisted wait result. No synthetic failure/result is input.
                if tool_llmobs_handle is not None:
                    with contextlib.suppress(Exception):
                        annotate_llmobs_span(
                            span=tool_llmobs_handle.span,
                            tags={**tool_llmobs_tags, "status": "waiting"},
                        )
                        tool_llmobs_handle.close()
            else:
                await _finalize_tool_result()
