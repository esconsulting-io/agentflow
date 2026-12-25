# pyright: reportOptionalMemberAccess=false, reportAttributeAccessIssue=false
"""Prepare tool and sub-agent runners, including background dispatch and delegated history."""

import asyncio
from collections.abc import Callable
import dataclasses
from datetime import datetime
import json
from typing import Any, Literal, cast

from pydantic import BaseModel, ValidationError

from agentflow_core import conversation_part_store
from agentflow_core.agents.tool_dispatch import (
    _is_well_formed_tool_call,
    _normalize_background_status,
    _record_context_error,
    _tool_call_function_name,
    _ToolCallBatch,
)
from agentflow_core.batch.job_store import create_job, get_status
from agentflow_core.batch.payloads import AsyncJobTarget
from agentflow_core.config.settings import SUB_AGENT_MAX_DEPTH
from agentflow_core.content_sources.registry import extension_registry
from agentflow_core.context.message_roles import MessageRole
from agentflow_core.context.system_context import named_context_block
from agentflow_core.context.tool_context import (
    apply_tool_approval_policy,
    get_auth_principal,
    get_tenant_id,
    get_tool_approval_policy,
    get_user_id,
)
from agentflow_core.conversations.conversation_records import format_conversation_recall_best_effort
from agentflow_core.conversations.history_rebuilder import (
    get_sub_agent_scoped_history_cached,
)
from agentflow_core.database.job_control import job_identity
from agentflow_core.database.proposed_assignments import proposed_setup_payload
from agentflow_core.evals.reference import eval_environment_now
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.execution.admitted_runtime_identity import capture_admitted_runtime_identity
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.execution.scoped_runtime import (
    capture_runtime_model_policy_overlay,
    effective_memory_policy,
)
from agentflow_core.execution_contract import (
    ExecutionType,
    build_execution_part_id,
)
from agentflow_core.job_admission import JobMetadata, background_display_config
from agentflow_core.memory.auto_recall import (
    auto_recall_archival_memory,
    auto_recall_conversations,
)
from agentflow_core.memory.recall import (
    build_archival_recall_items,
    build_archival_recall_metadata,
)
from agentflow_core.model_requests.message_seq import message_seq
from agentflow_core.models.call_overrides import resolve_sub_agent_tool_overrides
from agentflow_core.models.executable import (
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
    adopt_owned_seq_block,
    reserve_owned_seq_block,
)
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.tool_arguments import (
    parse_tool_input_to_args,
    validate_pydantic_arguments_preserving_explicit_nulls,
)
from agentflow_core.tool_auth import require_tool_runtime_policy
from agentflow_core.tool_results.result_bounding import tool_result_budget_tokens
from agentflow_core.tools.argument_locks import framework_filled_arguments
from agentflow_core.tools.foreground_approvals import (
    captured_agent_approval_continuation,
    foreground_tool_approval_scope,
    scoped_foreground_approval_events,
)
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from agentflow_core.utils.async_tasks import fire_and_forget

logger = get_logger()

_DELEGATED_MEMORY_RECALL_TIMEOUT_SEC = 5.0


async def _apply_delegated_agent_memory(
    child_context: RuntimeContext,
    *,
    sub_agent: Any,
    query: str,
    user_id: str | None,
    conversation_id: str | None,
) -> None:
    # Delegated agents use their own recall policy and query, just as in a direct chat.
    child_context.set_archival_recall_items([])
    memory_policy = effective_memory_policy(
        sub_agent.config.memory_policy,
        None,
        get_auth_principal(),
        memory_enabled=child_context.memory_enabled,
        chat_search_enabled=child_context.chat_search_enabled,
    )
    child_context.set_memory_policy(memory_policy)
    agent_id = sub_agent._db_agent_id
    archival_task = (
        auto_recall_archival_memory(
            memory_policy=memory_policy,
            user_id=user_id,
            message=query,
            agent_id=agent_id,
            timeout_sec=_DELEGATED_MEMORY_RECALL_TIMEOUT_SEC,
            label=f"delegated {sub_agent.name} archival_recall",
        )
        if memory_policy.archival_auto_recall
        else asyncio.sleep(0, result=None)
    )
    conversation_task = (
        auto_recall_conversations(
            memory_policy=memory_policy,
            user_id=user_id,
            agent_id=agent_id,
            query=query,
            exclude_conversation_id=conversation_id,
            timeout_sec=_DELEGATED_MEMORY_RECALL_TIMEOUT_SEC,
            label=f"delegated {sub_agent.name} conversation_recall",
        )
        if agent_id and memory_policy.conversation_auto_recall
        else asyncio.sleep(0, result=None)
    )
    archival_recall, conversation_recall = await asyncio.gather(archival_task, conversation_task)
    if archival_recall is not None and archival_recall.matches:
        child_context.set_archival_recall_items(build_archival_recall_items(list(archival_recall.matches)))
    if conversation_recall is not None and conversation_recall.matches:
        body = await format_conversation_recall_best_effort(
            list(conversation_recall.matches),
            max_total_chars=memory_policy.conversation_max_chars,
            max_matches=memory_policy.conversation_limit,
            timeout_sec=_DELEGATED_MEMORY_RECALL_TIMEOUT_SEC,
            label=f"delegated {sub_agent.name} format_conversation_recall",
        )
        if body:
            child_context.user_prompt_reminder_blocks.append(named_context_block("past_conversations", body))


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


def _get_effective_approval_config(tool_manager: Any, tool_obj: Any, tool_name: str) -> Any:
    getter = getattr(tool_manager, "get_effective_approval_config", None)
    if callable(getter):
        return getter(tool_name)
    return getattr(tool_obj, "approval_config", None)


@dataclasses.dataclass(frozen=True)
class _PreparedToolCall:
    tool_name: str
    tool_call_id: str
    raw_args: str
    tool_args: dict[str, Any]
    tool_obj: Any
    is_sub_agent: bool
    sub_agent_control_field_names: frozenset[str]
    tool_blocking: bool
    display_metadata: dict[str, Any] | None
    effective_approval: Any
    # The workspace's argument locks for a plain tool as this call runs with them.
    locked_arguments: dict[str, Any]


def _require_background_internal_auth(*, operation: str, tool_name: str) -> str:
    tenant_id = get_tenant_id()
    user_id = get_user_id()
    if not tenant_id or not user_id:
        raise ValueError(
            f"Non-blocking {operation} '{tool_name}' requires tenant and user context for background execution."
        )
    if not extension_registry.internal_proxy_available():
        raise ValueError(
            f"Non-blocking {operation} '{tool_name}' requires the installation’s internal proxy authentication. "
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


def _build_non_blocking_result(*, status: str, job_id: str, tool_call_id: str) -> dict[str, str]:
    return {
        "status": status,
        "task_id": job_id,
        "tool_call_id": tool_call_id,
        "mode": "non_blocking",
    }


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
    task.update(background_display_config(display_metadata))
    tasks.append(task)
    context.add_custom_metric("background_tasks", tasks)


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
        "task_id": job_identity.background_job_id(
            context.conversation_id, "sub_agent" if role == "sub_agent" else "tool", tool_call_id
        ),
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


class ToolRunnersMixin:
    """Build the callable and its execution context for one tool request."""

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
        job_id = job_identity.background_job_id(context.conversation_id, job_id_prefix, tool_call_id)
        target = AsyncJobTarget(agent_id=self.agent_id, conversation_id=context.conversation_id)
        config_payload = {
            "background_auth_mode": _require_background_internal_auth(operation=operation, tool_name=tool_name),
            "operation": operation,
            "mode": "non_blocking",
            "agent_id": self.sub_agent_parent_id if operation == "sub_agent_async" else target.agent_id,
            "conversation_id": target.conversation_id,
            "message_id": context.message_id,
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "parent_call_id": context.call_id,
            "root_call_id": context.root_call_id,
            "raw_args": raw_args,
            "proposed_setup": proposed_setup_payload(self._tool_assignment_owner(tool_name)[0]),
            "persist_trace_phases": context.persist_trace_phases,
        }
        if operation == "sub_agent_async":
            config_payload.update(
                {
                    "request_context": batch.request_context.to_payload()
                    if batch.request_context is not None
                    else None,
                    "temperature": batch.params.temperature,
                    "max_tokens": batch.params.max_tokens,
                    "top_p": batch.params.top_p,
                    "frequency_penalty": batch.params.frequency_penalty,
                    "presence_penalty": batch.params.presence_penalty,
                    "show_reasoning": batch.params.show_reasoning,
                }
            )
        else:
            config_payload["executing_agent_id"] = self.sub_agent_parent_id
            runtime_snapshot = ToolRuntimeSnapshot.from_request_context(batch.request_context)
            config_payload["tool_runtime"] = runtime_snapshot.to_payload()
        if extra_config:
            config_payload.update(extra_config)
        config_payload.update(background_display_config(display_metadata))

        current_principal = get_auth_principal()
        model_policy_overlay = capture_runtime_model_policy_overlay(current_principal)
        runtime_scope_snapshot = RuntimeScopeSnapshot.capture(current_principal)
        if operation == "sub_agent_async":
            admitted_identity = capture_admitted_runtime_identity(context)
            if admitted_identity is not None:
                config_payload["admitted_runtime_identity"] = admitted_identity.model_dump(mode="json")
        metadata = JobMetadata(
            operation=operation,
            config=config_payload,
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
        job_id = job_identity.background_job_id(context.conversation_id, job_id_prefix, tool_call_id)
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

        block_size = conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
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
        # An unreadable scoped history must block delegation to avoid silently losing context.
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
            runtime_events.log_tool_interaction_persist_skipped(logger, event.call_id, event.type.value, error_message)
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

    def _tool_dispatch_order(self, call: dict[str, Any]) -> Literal["coordination", "parallel", "serial"]:
        """Only explicit safe operations overlap; coordination never gates its own children."""
        try:
            name = self.tool_manager.resolve_tool_name(call["function"]["name"])
            tool = self.tool_manager.get_tool(name)
        except Exception:  # noqa: BLE001 - actual dispatch reports lookup failures through its normal result path
            logger.debug("Tool lookup failed while planning concurrency", exc_info=True)
            return "serial"
        if tool is not None and (
            tool.role == ExecutionType.SUB_AGENT or getattr(tool, "concurrency", None) == "coordination"
        ):
            return "coordination"
        return "parallel" if getattr(tool, "parallel_safe", False) is True else "serial"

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
        tool_obj = self._resolve_tool_call_for_execution(tool_name=tool_name)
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

        native_async = (
            not is_sub_agent
            and tool_obj is not None
            and tool_obj.supports_async
            and tool_obj.async_execution == "native"
        )
        tool_blocking = (
            tool_args.get("blocking", not native_async)
            if not is_sub_agent or "blocking" in sub_agent_control_field_names
            else True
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
                # Native async APIs already own durable admission and delivery.
                # Their blocking control chooses receipt versus reply, not another worker.
                if native_async:
                    tool_blocking = True

        locked_arguments = self.tool_manager.get_locked_arguments(tool_name) if tool_obj is not None else {}
        return _PreparedToolCall(
            locked_arguments=locked_arguments,
            tool_name=tool_name,
            tool_call_id=raw_tool_call_id,
            raw_args=raw_args,
            tool_args=tool_args,
            tool_obj=tool_obj,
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
        job ``extra_config`` payload and the deferred setup task.

        Pulled out of ``_run_single_tool`` so that method has one runner-factory
        assignment site (no ``make_runner`` redeclaration) and a flatter body.
        """
        context = batch.context
        if context.depth >= SUB_AGENT_MAX_DEPTH:
            raise ValueError(
                f"Sub-agent depth limit ({SUB_AGENT_MAX_DEPTH}) exceeded — "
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

        tool_overrides, selected_tools, sa_voice_override, sa_style_override, sa_verbosity_override = (
            self._sub_agent_overrides(
                tool_args=tool_args, sub_agent_control_field_names=sub_agent_control_field_names, sub_agent=sub_agent
            )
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
            "model": None,
            "reasoning": None,
            "temperature": batch.params.temperature,
            "max_tokens": batch.params.max_tokens,
            "top_p": batch.params.top_p,
            "frequency_penalty": batch.params.frequency_penalty,
            "presence_penalty": batch.params.presence_penalty,
            "show_reasoning": batch.params.show_reasoning,
            "voice": sa_voice_override,
            "style": sa_style_override,
            "verbosity": sa_verbosity_override,
            "request_context": child_context,
            "selected_tools": selected_tools,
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
                child_context,
                task_id=job_identity.background_job_id(
                    context.conversation_id, job_identity.SUB_AGENT_ASYNC_JOB_ID_PREFIX, tool_call_id
                ),
            )
            if context.conversation_id
            else child_context
        )
        dispatch_extra_config = {
            "request_context": dispatch_request_context.to_payload(),
            "selected_tools": selected_tools,
            "scoped_history": scoped_history,
            "initial_seq": child_initial_seq,
            "seq_block_end": child_seq_block_end,
            "temperature": batch.params.temperature,
            "max_tokens": batch.params.max_tokens,
            "top_p": batch.params.top_p,
            "frequency_penalty": batch.params.frequency_penalty,
            "presence_penalty": batch.params.presence_penalty,
            "show_reasoning": batch.params.show_reasoning,
            "voice": sa_voice_override,
            "style": sa_style_override,
            "verbosity": sa_verbosity_override,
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
        """A plain tool's locks and resolved defaults; delegated agents have no framework-filled arguments."""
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
            agent_id=self.sub_agent_parent_id,
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            observed_seqs=batch.observed_seqs,
            cancellation_token=context.cancellation_token,
            request_context=batch.request_context,
            result_model=result_model,
            result_budget_tokens=tool_result_budget_tokens(result_model) if result_model is not None else None,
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
        execution_guard_context = self._build_tool_execution_guard(tool_name, runtime)
        if execution_guard_context is not None:
            run_kwargs["execution_guard"] = execution_guard_context
        dispatch_extra_config = {
            "tool_auth": tool_obj.auth,
            "tool_supports_async": tool_obj.supports_async,
            "tool_replay_policy": tool_obj.side_effects,
            "filled_arguments": filled_arguments,
        }

        approval_scope = None
        if (
            batch.expected_tools == 1
            and captured_agent_approval_continuation() is not None
            and self.agent_id is not None
            and context.conversation_id is not None
            and batch.request_context is not None
        ):
            assignment_owner, fingerprints = self._tool_assignment_owner(tool_name)
            if assignment_owner is None or self.sub_agent_parent_id is None:
                raise PermissionError("Foreground approval lost its executing agent or tool assignment owner")
            approval_scope = foreground_tool_approval_scope(
                agent_id=self.sub_agent_parent_id,
                tool_assignment_agent_id=assignment_owner,
                tool=tool_obj,
                request_part_id=build_execution_part_id(context.conversation_id, tool_call_id),
                request_context=batch.request_context,
                runtime=runtime,
                fingerprints=fingerprints,
                persist_trace_phases=context.persist_trace_phases,
            )

        def make_runner() -> Any:
            events = tool_obj.run(**run_kwargs)
            return scoped_foreground_approval_events(events, approval_scope) if approval_scope is not None else events

        return make_runner, dispatch_extra_config

    def _sub_agent_overrides(
        self, *, tool_args: dict[str, Any], sub_agent_control_field_names: frozenset[str], sub_agent: Any
    ):
        # Delegation uses the child's own model and reasoning configuration.
        # The parent run's explicit sampling overrides remain available to it.
        tool_overrides = resolve_sub_agent_tool_overrides(tool_args, sub_agent_control_field_names)
        # Narrow inherited tools, preserving the worker's separately authorized background capabilities.
        selected_tools = (
            sorted(
                self.inherited_tool_names.intersection(sub_agent.tool_manager.tools)
                | {
                    name
                    for name in sub_agent._own_assignment_tool_names
                    if getattr(sub_agent.tool_manager.get_tool(name), "requires_background_run", False)
                }
            )
            if self.inherited_tool_names is not None and getattr(type(sub_agent), "_inherit_parent_tools", False)
            else None
        )
        sa_voice_override = tool_overrides.voice
        sa_style_override = tool_overrides.style
        sa_verbosity_override = tool_overrides.verbosity
        return tool_overrides, selected_tools, sa_voice_override, sa_style_override, sa_verbosity_override
