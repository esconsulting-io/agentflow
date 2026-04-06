"""
ToolExecutor - Handles concurrent tool execution with event streaming.

Extracted from Agent to reduce complexity and improve maintainability.
"""

import asyncio
import contextlib
import dataclasses
import os
import time
from typing import TYPE_CHECKING, Any

from framework.batch.job_store import JobMetadata, create_job, get_status
from framework.cancellation import OperationCancelled
from framework.context.tool_context import ensure_request_cache, get_tenant_id, get_user_id
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import MessageRole
from framework.models.executable import (
    USER_INTERACTION_EVENT_TYPES,
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
    annotate_llmobs_span,
    build_llmobs_context_tags,
    sanitize_llmobs_value,
    start_llmobs_span,
)
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService
from framework.tools.clean_validation import parse_tool_input_to_args
from framework.tools.result_summarizers import cache_large_result
from framework.utils.serialization import serialize_tool_result

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from framework.agents.agent import Agent
    from framework.agents.conversation_memory import ConversationMemoryManager
    from framework.tools.tool_manager import ToolManager

logger = get_logger()

# Strong references to fire-and-forget tasks to prevent GC before completion.
_background_tasks: set[asyncio.Task] = set()

MAX_SUB_AGENT_DEPTH = 4


def remap_history_seq_map(
    *,
    prior_history: list[dict[str, Any]],
    prior_seq_map: list[int | None] | None,
    pruned_history: list[dict[str, Any]],
) -> list[int | None] | None:
    """Re-align a seq_map after history pruning.

    Maps each message in `pruned_history` back to its seq number from
    `prior_seq_map` by object identity, returning None for messages that
    have no prior seq (e.g. newly appended messages).
    """
    if prior_seq_map is None:
        return None
    seq_by_id = {id(msg): seq for msg, seq in zip(prior_history, prior_seq_map, strict=True)}
    return [seq_by_id.get(id(msg)) for msg in pruned_history]


class ToolExecutor:
    """
    Handles concurrent execution of tool calls with event streaming.

    This class is responsible for:
    - Executing multiple tool calls concurrently
    - Streaming events back to the caller
    - Managing conversation history updates
    - Persisting execution records to the database
    """

    def __init__(
        self,
        tool_manager: "ToolManager",
        sub_agents: dict[str, "Agent"],
        memory_manager: "ConversationMemoryManager",
        agent_name: str,
        agent_id: str | None = None,
    ):
        """
        Initialize the ToolExecutor.

        Args:
            tool_manager: The agent's tool manager for looking up tools.
            sub_agents: Dictionary of registered sub-agents.
            memory_manager: Conversation memory manager for history management.
            agent_name: Name of the parent agent (for logging).
            agent_id: Database ID of the parent agent for durable async job dispatch.
        """
        self.tool_manager = tool_manager
        self.sub_agents = sub_agents
        self.memory_manager = memory_manager
        self.agent_name = agent_name
        self.agent_id = agent_id

    async def execute(
        self,
        tool_calls: list[dict[str, Any]],
        context: ExecutionContext,
        *,
        content: str = "",
        reasoning_content: str = "",
        model_override: str | None = None,
        temperature_override: float | None = None,
        max_tokens_override: int | None = None,
        top_p_override: float | None = None,
        frequency_penalty_override: float | None = None,
        presence_penalty_override: float | None = None,
        reasoning_effort: str | None = None,
        request_context: dict[str, Any] | None = None,
        cancel_on_first_failure: bool = False,
    ) -> "AsyncIterator[Event]":
        """
        Execute tool calls concurrently and yield events.

        Args:
            tool_calls: List of tool calls to execute.
            context: Execution context with conversation state.
            content: Assistant message content that preceded tool calls (current turn only).
            model_override: Optional model override for tool execution.
            temperature_override: Optional temperature override.
            max_tokens_override: Optional max_tokens override.
            top_p_override: Optional top_p override.
            frequency_penalty_override: Optional frequency_penalty override.
            presence_penalty_override: Optional presence_penalty override.
            reasoning_effort: Optional reasoning_effort override.
            request_context: Request context for personalization.

        Yields:
            Event: Stream of execution events.
        """
        if not tool_calls:
            return

        # Prime a mutable request-scoped cache in the parent execution context so
        # sibling tool tasks can share per-request state via contextvars.
        ensure_request_cache()

        def _record_context_error(op: str, exc: Exception) -> None:
            errors = context.get_custom_metrics().get("persistence_errors", [])
            if not isinstance(errors, list):
                errors = []
            errors.append({"op": op, "error_type": type(exc).__name__, "error_message": str(exc)})
            context.add_custom_metric("persistence_errors", errors)

        def _record_background_task(result_payload: dict[str, Any], tool_name: str) -> None:
            """
            Surface non-blocking task handles on root END metrics.

            This ensures non-streaming /chat clients can reliably discover
            task_id values even when nested verbose events are hidden.
            """
            tasks = context.get_custom_metrics().get("background_tasks", [])
            if not isinstance(tasks, list):
                tasks = []
            task_entry = {
                "task_id": result_payload.get("task_id"),
                "tool_call_id": result_payload.get("tool_call_id"),
                "tool_name": tool_name,
                "status": result_payload.get("status"),
                "mode": result_payload.get("mode"),
            }
            tasks.append(task_entry)
            context.add_custom_metric("background_tasks", tasks)

        def _normalize_background_status(raw_status: Any) -> str:
            status = str(raw_status or "running")
            if status == "processing":
                return "running"
            return status

        def _build_non_blocking_result(*, status: str, job_id: str, tool_call_id: str) -> dict[str, str]:
            return {
                "status": status,
                "task_id": job_id,
                "tool_call_id": tool_call_id,
                "mode": "non_blocking",
            }

        async def _emit_non_blocking_start(
            *,
            role: str,
            tool_call_id: str,
            tool_name: str,
            tool_args: dict[str, Any],
            display_metadata: dict[str, Any] | None,
            execution_status: str,
            extra_additional_data: dict[str, Any] | None = None,
        ) -> None:
            additional = {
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
                        label=(display_metadata or {}).get("label"),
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

        # Ensure conversation history exists
        if context.conversation_history is None:
            context.conversation_history = []

        if isinstance(context.conversation_history_seq_map, list) and len(context.conversation_history_seq_map) != len(
            context.conversation_history
        ):
            logger.warning(
                "conversation_history_seq_map length mismatch in ToolExecutor "
                "(seq_map=%d, history=%d); disabling checkpoint reuse for this prune",
                len(context.conversation_history_seq_map),
                len(context.conversation_history),
            )
            context.conversation_history_seq_map = None

        def _append_history_message(
            message: dict[str, Any],
            *,
            seq: int | None = None,
        ) -> None:
            context.conversation_history.append(message)
            if isinstance(context.conversation_history_seq_map, list):
                context.conversation_history_seq_map.append(seq)

        # Include reasoning_content so Anthropic's stateless thinking API
        # can replay it on the next turn (LiteLLM handles the passback).
        assistant_msg: dict[str, Any] = {
            "role": MessageRole.ASSISTANT,
            "content": content,
            "tool_calls": tool_calls,
        }
        if reasoning_content:
            assistant_msg["reasoning_content"] = reasoning_content
        assistant_tool_turn_index = len(context.conversation_history)
        _append_history_message(assistant_msg)

        # Set up concurrent execution infrastructure
        event_queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=200)
        tool_results: dict[str, dict[str, Any]] = {}
        tool_request_part_seqs: dict[str, int] = {}
        tool_response_part_seqs: dict[str, int] = {}
        expected_tools = len(tool_calls)
        completed_count = 0
        spawned_tasks: list[asyncio.Task[Any]] = []
        # When cancel_on_first_failure is True, set this event on first error
        # so sibling tasks can check and bail out early.
        sibling_failure_event: asyncio.Event | None = asyncio.Event() if cancel_on_first_failure else None

        async def _dispatch_non_blocking(
            *,
            role: str,
            job_id_prefix: str,
            operation: str,
            tool_call_id: str,
            tool_name: str,
            tool_args: dict[str, Any],
            raw_args: str,
            display_metadata: dict[str, Any] | None,
            extra_config: dict[str, Any] | None = None,
            extra_additional_data: dict[str, Any] | None = None,
        ) -> dict[str, str]:
            """Shared non-blocking dispatch for tools and sub-agents."""
            job_id = f"{job_id_prefix}_{tool_call_id}"
            existing_job = await get_status(job_id)
            if existing_job:
                existing_status = _normalize_background_status(existing_job.get("status"))
                await _emit_non_blocking_start(
                    role=role,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    display_metadata=display_metadata,
                    execution_status=existing_status,
                    extra_additional_data=extra_additional_data,
                )
                result = _build_non_blocking_result(status=existing_status, job_id=job_id, tool_call_id=tool_call_id)
                tool_results[tool_call_id] = {
                    "tool_name": tool_name,
                    "result": result,
                    "success": existing_status not in {"failed", "cancelled"},
                }
                _record_background_task(result, tool_name)
                return result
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
                "model_override": model_override,
                "temperature_override": temperature_override,
                "max_tokens_override": max_tokens_override,
                "top_p_override": top_p_override,
                "frequency_penalty_override": frequency_penalty_override,
                "presence_penalty_override": presence_penalty_override,
                "reasoning_effort": reasoning_effort,
                "request_context": request_context,
            }
            if extra_config:
                config_payload.update(extra_config)
            metadata = JobMetadata(
                operation=operation,
                config=config_payload,
                tenant_id=get_tenant_id(),
            )
            await create_job(
                job_id=job_id,
                user_id=get_user_id(),
                items=[{"tool_call_id": tool_call_id, "tool_name": tool_name, "input": tool_args}],
                metadata=metadata,
            )
            await _emit_non_blocking_start(
                role=role,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                tool_args=tool_args,
                display_metadata=display_metadata,
                execution_status="queued",
                extra_additional_data=extra_additional_data,
            )
            result = _build_non_blocking_result(status="queued", job_id=job_id, tool_call_id=tool_call_id)
            tool_results[tool_call_id] = {
                "tool_name": tool_name,
                "result": result,
                "success": True,
            }
            _record_background_task(result, tool_name)
            return result

        async def execute_single_tool(tool_call: dict[str, Any]) -> None:
            nonlocal completed_count
            tool_name = (tool_call.get("function") or {}).get("name")
            tool_call_id = tool_call.get("id")
            raw_args = (tool_call.get("function") or {}).get("arguments", "")
            tool_args: dict[str, Any] = {}
            final_result: Any = None
            runner = None
            display_metadata: dict[str, Any] | None = None
            terminal_part_seq: int | None = None
            cached_summary: dict | None = None
            tool_blocking: bool = True
            tool_start_time = time.perf_counter()
            is_sub_agent_call = tool_name in self.sub_agents if tool_name else False
            _llmobs_span_kind = "agent" if is_sub_agent_call else "tool"
            _llmobs_exec_role = "sub_agent" if is_sub_agent_call else "tool"
            tool_llmobs_handle = start_llmobs_span(
                _llmobs_span_kind,
                name=tool_name or "<unknown>",
                ml_app=os.getenv("DD_LLMOBS_ML_APP") or os.getenv("DD_SERVICE") or self.agent_name,
                session_id=context.conversation_id or context.root_call_id or context.call_id,
                tags=build_llmobs_context_tags(
                    context,
                    executable_name=tool_name or "<unknown>",
                    executable_role=_llmobs_exec_role,
                    request_context=request_context,
                ),
            )
            tool_llmobs_tags = build_llmobs_context_tags(
                context,
                executable_name=tool_name or "<unknown>",
                executable_role=_llmobs_exec_role,
                request_context=request_context,
            )
            terminal_error_result: dict[str, Any] | None = None

            try:
                if not tool_name or not tool_call_id:
                    raise ValueError("Malformed tool call (missing id or function.name)")

                tool_obj = self.tool_manager.get_tool(tool_name)
                is_sub_agent = tool_name in self.sub_agents

                tool_args = parse_tool_input_to_args(
                    tool_name=tool_name,
                    raw_input=raw_args,
                    args_model=getattr(tool_obj, "args_schema", None) if tool_obj else None,
                )
                tool_blocking = tool_args.get("blocking", True)
                if not isinstance(tool_blocking, bool):
                    raise ValueError(f"Invalid 'blocking' value for '{tool_name}': expected boolean.")

                with contextlib.suppress(Exception):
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

                # Record execution start in database
                _start_part_coro = None
                if context.conversation_id:
                    try:
                        display_obj = tool_obj if tool_obj is not None else self.sub_agents.get(tool_name)
                        if display_obj:
                            display_metadata = display_obj.get_display_metadata()
                        tool_seq = context.next_seq()
                        tool_request_part_seqs[tool_call_id] = tool_seq
                        part_type = "sub_agent_request" if is_sub_agent else "tool_request"
                        _start_part_coro = ExecutionService.start_execution_part(
                            call_id=tool_call_id,
                            conversation_id=context.conversation_id,
                            tool_name=tool_name,
                            part_type=part_type,
                            input_data=tool_args,
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            display_metadata=display_metadata,
                            seq=tool_seq,
                            status="queued" if not tool_blocking else "running",
                        )
                        if is_sub_agent:
                            # For sub-agents, defer the await — run in parallel below.
                            pass
                        else:
                            # Fire-and-forget for regular tools: this write is
                            # observability-only and the complete_execution_part
                            # call after tool completion ensures eventual consistency.
                            _task = asyncio.create_task(_start_part_coro)
                            _background_tasks.add(_task)

                            def _on_done(t: asyncio.Task) -> None:
                                _background_tasks.discard(t)
                                with contextlib.suppress(Exception):
                                    if not t.cancelled() and t.exception():
                                        _record_context_error(
                                            "ExecutionService.start_execution_part (background)",
                                            t.exception(),
                                        )

                            _task.add_done_callback(_on_done)
                            _start_part_coro = None  # already scheduled
                    except (ValueError, TypeError, RuntimeError) as e:
                        _record_context_error("ExecutionService.start_execution_part", e)
                        _start_part_coro = None

                # Check for cancellation before executing the tool
                if context.cancellation_token and context.cancellation_token.is_set():
                    raise OperationCancelled(tool_call_id)

                # Check if a sibling tool already failed (cancel_on_first_failure mode)
                if sibling_failure_event and sibling_failure_event.is_set():
                    raise RuntimeError("Cancelled: a sibling tool failed")

                # Execute tool or sub-agent.
                # Sub-agents must run through the native sub-agent path to avoid
                # duplicate lifecycle emission from wrapper-tool + sub-agent run.
                if is_sub_agent:
                    if context.depth >= MAX_SUB_AGENT_DEPTH:
                        raise ValueError(
                            f"Sub-agent depth limit ({MAX_SUB_AGENT_DEPTH}) exceeded — "
                            f"possible recursive delegation cycle involving '{tool_name}'"
                        )
                    sub_agent = self.sub_agents[tool_name]
                    # Write the delegated query as a user part inside the sub-agent scope
                    delegated_query = (
                        tool_args.get("query") or tool_args.get("message") or tool_args.get("input") or str(tool_args)
                    )
                    # Capture seq values synchronously before any async work so
                    # the history read uses a consistent snapshot.
                    current_seq = context.seq_counter  # capture before next_seq() advances it
                    delegated_query_seq = context.next_seq()

                    # Run all three DB operations in parallel — they are independent:
                    # start_execution_part (write), record_delegated_query (write),
                    # get_sub_agent_history (read using pre-captured current_seq).
                    scoped_history: list[dict[str, Any]] = []
                    if context.conversation_id:
                        _gather_coros: list[Any] = []

                        # 1. start_execution_part (deferred from above)
                        if _start_part_coro is not None:
                            _gather_coros.append(_start_part_coro)

                        # 2. record_delegated_query
                        _gather_coros.append(
                            ExecutionService.record_delegated_query(
                                conversation_id=context.conversation_id,
                                parent_call_id=tool_call_id,
                                root_call_id=context.root_call_id,
                                content=delegated_query,
                                seq=delegated_query_seq,
                            )
                        )

                        # 3. get_sub_agent_history
                        _gather_coros.append(
                            ConversationService.get_sub_agent_history(
                                conversation_id=context.conversation_id,
                                tool_name=tool_name,
                                before_seq=current_seq,
                            )
                        )

                        try:
                            results = await asyncio.gather(*_gather_coros, return_exceptions=True)
                            # The history result is always the last coroutine.
                            history_result = results[-1]
                            if isinstance(history_result, BaseException):
                                _record_context_error("ConversationService.get_sub_agent_history", history_result)
                            elif history_result:
                                from framework.agents.agent import Agent

                                scoped_history = Agent._build_sub_agent_scoped_history(history_result)

                            # Log errors from the write operations.
                            for i, res in enumerate(results[:-1]):
                                if isinstance(res, BaseException):
                                    label = (
                                        "ExecutionService.start_execution_part"
                                        if i == 0 and _start_part_coro is not None
                                        else "ExecutionService.record_delegated_query"
                                    )
                                    _record_context_error(label, res)
                        except (ValueError, TypeError, RuntimeError) as e:
                            _record_context_error("sub-agent DB setup gather", e)

                    if not tool_blocking:
                        logger.info(
                            "Dispatching non-blocking sub-agent '%s' (call_id=%s, depth=%d)",
                            tool_name,
                            tool_call_id,
                            context.depth,
                        )
                        final_result = await _dispatch_non_blocking(
                            role="sub_agent",
                            job_id_prefix="sub_agent",
                            operation="sub_agent_async",
                            tool_call_id=tool_call_id,
                            tool_name=tool_name,
                            tool_args=tool_args,
                            raw_args=raw_args,
                            display_metadata=display_metadata,
                            extra_config={
                                "scoped_history": scoped_history,
                                "initial_seq": context.seq_counter,
                            },
                        )
                        return
                    else:
                        # Prefer sub-agent-specific overrides from tool_args if the LLM specified them
                        sa_model_override = tool_args.get("model") or model_override
                        sa_temperature = tool_args.get("temperature")
                        sa_temperature_override = sa_temperature if sa_temperature is not None else temperature_override

                        runner = sub_agent.run(
                            input=raw_args,
                            call_id=tool_call_id,
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            stream=context.stream,
                            verbose=context.verbose,
                            conversation_id=context.conversation_id,
                            message_id=context.message_id,
                            conversation_history=scoped_history,
                            initial_seq=context.seq_counter,
                            model_override=sa_model_override,
                            temperature_override=sa_temperature_override,
                            max_tokens_override=max_tokens_override,
                            top_p_override=top_p_override,
                            frequency_penalty_override=frequency_penalty_override,
                            presence_penalty_override=presence_penalty_override,
                            reasoning_effort=reasoning_effort,
                            request_context=request_context,
                            cancellation_token=context.cancellation_token,
                            depth=context.depth + 1,
                        )
                elif tool_obj is not None:
                    if not tool_blocking:
                        _extra_data: dict[str, Any] | None = None
                        if getattr(tool_obj, "requires_approval", False):
                            _extra_data = {"require_approval": True}
                        final_result = await _dispatch_non_blocking(
                            role="tool",
                            job_id_prefix="tool",
                            operation="tool_async",
                            tool_call_id=tool_call_id,
                            tool_name=tool_name,
                            tool_args=tool_args,
                            raw_args=raw_args,
                            display_metadata=display_metadata,
                            extra_additional_data=_extra_data,
                        )
                        return
                    else:
                        runner = tool_obj.run(
                            input=raw_args,
                            call_id=tool_call_id,
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            stream=context.stream,
                            verbose=context.verbose,
                            conversation_id=context.conversation_id,
                            message_id=context.message_id,
                            model_override=model_override,
                            temperature_override=temperature_override,
                            request_context=request_context,
                            cancellation_token=context.cancellation_token,
                        )
                else:
                    raise ValueError(f"Unknown tool or sub-agent: {tool_name}")
                if runner is not None:
                    # Consume events from tool/sub-agent execution.
                    # Use a per-event timeout to prevent indefinite hangs
                    # (e.g. sub-agent LLM call that never returns).
                    from config.settings import DEFAULT_TOOL_TIMEOUT

                    _runner_iter = runner.__aiter__()
                    _event_timeout = DEFAULT_TOOL_TIMEOUT + 30  # generous per-event timeout
                    while True:
                        try:
                            event = await asyncio.wait_for(_runner_iter.__anext__(), timeout=_event_timeout)
                        except StopAsyncIteration:
                            break
                        except asyncio.TimeoutError:
                            logger.error(
                                "Tool/sub-agent %s (%s) timed out waiting for next event after %ds",
                                tool_name,
                                tool_call_id,
                                _event_timeout,
                            )
                            raise TimeoutError(
                                f"Tool '{tool_name}' timed out after {_event_timeout}s without producing events"
                            ) from None
                        # Reassign seq from parent context to ensure global ordering.
                        # Tools/sub-agents create their own ExecutionContext with seq starting at 0,
                        # which would cause their events to appear before the parent's text deltas.
                        # By reassigning seq here, all events have monotonically increasing values.
                        event_with_seq = dataclasses.replace(event, seq=context.next_seq())

                        is_user_interaction_event = event_with_seq.type in USER_INTERACTION_EVENT_TYPES

                        # Persist interaction events in the background so the
                        # approval/question event reaches the client immediately.
                        # Uses the original call_id (before rewrite) so
                        # _tool_events in conversations.py can reconstruct them.
                        if is_user_interaction_event and context.conversation_id and not is_sub_agent:
                            _ie = event_with_seq
                            _ic = context.conversation_id
                            _ir = context.root_call_id

                            async def _persist_interaction(ie=_ie, ic=_ic, ir=_ir) -> None:
                                try:
                                    payload = ie.content if isinstance(ie.content, dict) else {"value": ie.content}
                                    await ExecutionService.record_text_segment(
                                        conversation_id=ic,
                                        call_id=ie.call_id,
                                        parent_call_id=ie.call_id,
                                        root_call_id=ir,
                                        content="",
                                        seq=ie.seq,
                                        extra_metadata={
                                            "interaction_event_type": ie.type.value,
                                            "interaction_payload": payload,
                                        },
                                        part_id=f"fg_interaction_{ie.call_id}_{ie.seq}",
                                    )
                                except (ValueError, TypeError, RuntimeError):
                                    logger.warning("Failed to persist foreground interaction event", exc_info=True)

                            _task = asyncio.create_task(_persist_interaction())
                            _background_tasks.add(_task)
                            _task.add_done_callback(_background_tasks.discard)

                        # When verbose=False, nested events are suppressed, but
                        # user-interaction events (approvals, questions) must
                        # always reach the client. Re-attach to the parent call_id
                        # so they render in the visible container.
                        if is_user_interaction_event and not context.verbose:
                            event_with_seq = dataclasses.replace(
                                event_with_seq,
                                call_id=context.call_id,
                                parent_call_id=context.parent_call_id,
                                root_call_id=context.root_call_id,
                            )
                        if context.verbose or is_user_interaction_event:
                            await event_queue.put(event_with_seq)

                        if event_with_seq.type == EventType.END and isinstance(event_with_seq.content, dict):
                            final_result = event_with_seq.content.get("result")
                            terminal_part_seq = event_with_seq.seq
                        elif event_with_seq.type == EventType.ERROR:
                            final_result = event_with_seq.content
                            terminal_part_seq = event_with_seq.seq

                # Record result
                is_error_result = isinstance(final_result, dict) and "error_message" in final_result
                llm_result = final_result if final_result is not None else ""

                if (
                    tool_name in {"planning", "update_plan"}
                    and isinstance(llm_result, dict)
                    and "artifact_id" in llm_result
                ):
                    llm_result = {k: v for k, v in llm_result.items() if k != "artifact_id"}

                cached_summary = None
                if not is_error_result and isinstance(llm_result, dict):
                    cached_summary = await cache_large_result(
                        result=llm_result,
                        tool_name=tool_name,
                        conversation_id=context.conversation_id,
                    )

                tool_results[tool_call_id] = {
                    "tool_name": tool_name,
                    "result": llm_result,
                    "success": not is_error_result,
                    "cached_summary": cached_summary,
                }

            except Exception as e:  # noqa: BLE001 — top-level task handler, must record all errors
                safe_call_id = tool_call_id or context.call_id
                safe_tool_name = tool_name or "<unknown>"

                error_result: dict[str, Any] = {
                    "error_message": str(e),
                    "error_type": type(e).__name__,
                }

                if (retryable := getattr(e, "is_retryable", None)) is not None:
                    error_result["retryable"] = retryable
                terminal_error_result = error_result

                # Signal sibling tasks to cancel if opt-in mode is enabled
                if sibling_failure_event and not sibling_failure_event.is_set():
                    sibling_failure_event.set()

                if tool_call_id:
                    tool_results[tool_call_id] = {
                        "tool_name": safe_tool_name,
                        "result": error_result,
                        "success": False,
                    }

                with contextlib.suppress(Exception):
                    terminal_part_seq = context.next_seq()
                    error_event = Event.error(
                        call_id=safe_call_id,
                        error_message=str(e),
                        error_type=type(e).__name__,
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                        metadata=context.metadata,
                        seq=terminal_part_seq,
                    )
                    if not context.verbose:
                        # Re-scope to parent so error is visible in the non-verbose stream
                        error_event = dataclasses.replace(
                            error_event,
                            call_id=context.call_id,
                            parent_call_id=context.parent_call_id,
                            root_call_id=context.root_call_id,
                        )
                    await event_queue.put(error_event)

            finally:
                # Record execution completion — derive cancellation state from the
                # in-memory token and result payload
                tool_result_data = tool_results.get(tool_call_id, {}) if tool_call_id else {}
                result = tool_result_data.get("result", terminal_error_result)
                if isinstance(result, dict):
                    output_data = result
                elif isinstance(result, str):
                    output_data = {"result": result, "type": "string"}
                elif result is not None:
                    output_data = {"result": str(result), "type": "other"}
                else:
                    output_data = None
                was_request_cancelled = bool(context.cancellation_token and context.cancellation_token.is_set())
                is_background_pending = (
                    isinstance(result, dict)
                    and result.get("mode") == "non_blocking"
                    and str(result.get("status")) in {"running", "queued", "processing"}
                )
                is_cancelled_result = (
                    isinstance(result, dict) and str(result.get("error_type") or "") == "OperationCancelled"
                )
                is_cancelled = is_cancelled_result or (
                    was_request_cancelled and (is_background_pending or not tool_result_data.get("success"))
                )
                if is_cancelled and not is_cancelled_result:
                    if isinstance(output_data, dict):
                        output_data["cancelled"] = True
                    else:
                        output_data = {"cancelled": True}
                exec_status = (
                    "cancelled" if is_cancelled else ("completed" if tool_result_data.get("success") else "failed")
                )
                exec_error = (
                    {"error_message": str(result)}
                    if (not tool_result_data.get("success") and exec_status != "cancelled")
                    else None
                )
                if tool_llmobs_handle is not None:
                    with contextlib.suppress(Exception):
                        annotate_llmobs_span(
                            span=tool_llmobs_handle.span,
                            output_data=sanitize_llmobs_value(
                                {
                                    "status": exec_status,
                                    "result": output_data,
                                    "error": exec_error,
                                    "tool_call_id": tool_call_id,
                                    "tool_name": tool_name,
                                }
                            ),
                            metrics={"duration_ms": (time.perf_counter() - tool_start_time) * 1000},
                            tags={**tool_llmobs_tags, "status": exec_status},
                        )
                    tool_llmobs_handle.close()

                if context.conversation_id and tool_call_id:
                    try:
                        if not is_background_pending or is_cancelled:
                            if terminal_part_seq is None:
                                terminal_part_seq = context.next_seq()
                            if tool_call_id in tool_request_part_seqs:
                                tool_response_part_seqs[tool_call_id] = terminal_part_seq
                            cached_meta = None
                            if cached_summary is not None:
                                cached_meta = {"cached_tool_result": cached_summary}
                            _complete_task = asyncio.create_task(
                                ExecutionService.complete_execution_part(
                                    part_id=tool_call_id,
                                    output_data=output_data,
                                    error_info=exec_error,
                                    status=exec_status,
                                    seq=terminal_part_seq,
                                    extra_metadata=cached_meta,
                                )
                            )
                            _background_tasks.add(_complete_task)

                            def _on_complete_done(t: asyncio.Task) -> None:
                                _background_tasks.discard(t)
                                with contextlib.suppress(Exception):
                                    if not t.cancelled() and t.exception():
                                        _record_context_error(
                                            "ExecutionService.complete_execution_part (background)",
                                            t.exception(),
                                        )

                            _complete_task.add_done_callback(_on_complete_done)
                    except (ValueError, TypeError, RuntimeError) as e:
                        _record_context_error("ExecutionService.complete_execution_part", e)

                completed_count += 1
                if completed_count == expected_tools:
                    with contextlib.suppress(Exception):
                        await event_queue.put(None)

        # Execute all tools concurrently
        from framework.observability.tracing import start_span as _te_start_span

        _te_dispatch_cm = _te_start_span(
            "tool_executor.dispatch",
            resource=f"{len(tool_calls)}_tools",
            tags={"concurrent_calls": len(tool_calls), "agent.name": self.agent_name},
        )
        _te_dispatch_span = _te_dispatch_cm.__enter__()
        try:
            for tool_call in tool_calls:
                spawned_tasks.append(asyncio.create_task(execute_single_tool(tool_call)))

            # Yield events as they come in.
            # Use a generous timeout to prevent infinite hangs if a tool task
            # gets stuck without producing events or sending the None sentinel.
            from config.settings import DEFAULT_TOOL_TIMEOUT

            queue_drain_timeout = DEFAULT_TOOL_TIMEOUT + 60  # tool timeout + 1min grace
            while True:
                try:
                    event = await asyncio.wait_for(event_queue.get(), timeout=queue_drain_timeout)
                except asyncio.TimeoutError:
                    logger.error(
                        "ToolExecutor event queue drain timed out after %ds — "
                        "possible hung tool task (expected=%d, completed=%d)",
                        queue_drain_timeout,
                        expected_tools,
                        completed_count,
                    )
                    break
                if event is None:
                    break
                yield event
                # Check for cancellation between events
                if context.cancellation_token and context.cancellation_token.is_set():
                    break
        finally:
            # Clean up any running tasks
            for t in spawned_tasks:
                if not t.done():
                    t.cancel()
            try:
                _te_dispatch_span.set_tag("tools.completed", completed_count)
                _te_dispatch_cm.__exit__(None, None, None)
            except (ValueError, TypeError, RuntimeError):
                pass

        # Update conversation history with tool results
        def _tool_history_seq(tool_call_id: str) -> int | None:
            if tool_call_id in tool_response_part_seqs:
                return tool_response_part_seqs[tool_call_id]
            return tool_request_part_seqs.get(tool_call_id)

        def _sort_key(call: dict[str, Any]) -> tuple[int, str]:
            cid = str(call.get("id") or "")
            seq = _tool_history_seq(cid) if cid else None
            return (seq if seq is not None else 0, cid)

        for tool_call in sorted(tool_calls, key=_sort_key):
            tool_call_id = tool_call.get("id")
            if not tool_call_id:
                continue
            result = tool_results.get(tool_call_id)
            if result:
                llm_result = result["result"]
                tool_name = result.get("tool_name")
                cached = result.get("cached_summary")

                content_for_history = serialize_tool_result(
                    cached if cached is not None else llm_result,
                    tool_name,
                )
                _append_history_message(
                    {
                        "role": MessageRole.TOOL,
                        "tool_call_id": tool_call_id,
                        "name": result["tool_name"],
                        "content": content_for_history,
                    },
                    seq=_tool_history_seq(tool_call_id),
                )

        if (
            isinstance(context.conversation_history_seq_map, list)
            and tool_request_part_seqs
            and (
                0 <= assistant_tool_turn_index < len(context.conversation_history_seq_map)
                and context.conversation_history_seq_map[assistant_tool_turn_index] is None
            )
        ):
            context.conversation_history_seq_map[assistant_tool_turn_index] = min(tool_request_part_seqs.values())

        # Prune conversation history if needed
        pre_prune_history = list(context.conversation_history)
        pre_prune_seq_map = (
            list(context.conversation_history_seq_map)
            if isinstance(context.conversation_history_seq_map, list)
            else None
        )
        context.conversation_history = await self.memory_manager.manage_conversation_history(
            context.conversation_history or [],
            conversation_id=(context.conversation_id if not context.parent_call_id else None),
            seq_map=context.conversation_history_seq_map,
        )
        context.conversation_history_seq_map = remap_history_seq_map(
            prior_history=pre_prune_history,
            prior_seq_map=pre_prune_seq_map,
            pruned_history=context.conversation_history,
        )
