"""
ToolExecutor - Handles concurrent tool execution with event streaming.

Extracted from Agent to reduce complexity and improve maintainability.
"""
import asyncio
import contextlib
import dataclasses
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType, MessageRole
from framework.models.executable import Event, EventType, ExecutionContext, EventMetadata
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService
from framework.services.source_derivation import (
    derive_sources_from_tool_calls,
    merge_sources,
    normalize_tool_calls,
)
from framework.tools.clean_validation import parse_tool_input_to_args
from framework.utils.serialization import serialize_tool_result

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from framework.agents.agent import Agent
    from framework.agents.conversation_memory import ConversationMemoryManager
    from framework.tools.tool_manager import ToolManager

logger = get_logger()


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
        build_llm_params_snapshot: Any,  # Callable from Agent
        extract_citations: Any,  # Callable from Agent
    ):
        """
        Initialize the ToolExecutor.
        
        Args:
            tool_manager: The agent's tool manager for looking up tools.
            sub_agents: Dictionary of registered sub-agents.
            memory_manager: Conversation memory manager for history management.
            agent_name: Name of the parent agent (for logging).
            build_llm_params_snapshot: Callable to build LLM params snapshot.
            extract_citations: Callable to extract citations from content.
        """
        self.tool_manager = tool_manager
        self.sub_agents = sub_agents
        self.memory_manager = memory_manager
        self.agent_name = agent_name
        self._build_llm_params_snapshot = build_llm_params_snapshot
        self._extract_citations = extract_citations
    
    async def execute(
        self,
        tool_calls: list[dict[str, Any]],
        context: ExecutionContext,
        *,
        content: str = "",
        accumulated_content: str | None = None,
        accumulated_tool_calls: list[dict[str, Any]] | None = None,
        content_parts: list[dict[str, Any]] | None = None,
        model_override: str | None = None,
        temperature_override: float | None = None,
        max_tokens_override: int | None = None,
        top_p_override: float | None = None,
        frequency_penalty_override: float | None = None,
        presence_penalty_override: float | None = None,
        reasoning_effort: str | None = None,
        effective_capabilities: dict[str, bool] | None = None,
        sources: dict[str, Any] | None = None,
        request_context: dict[str, Any] | None = None,
    ) -> "AsyncIterator[Event]":
        """
        Execute tool calls concurrently and yield events.
        
        Args:
            tool_calls: List of tool calls to execute.
            context: Execution context with conversation state.
            content: Assistant message content that preceded tool calls (current turn only).
            accumulated_content: Full content across all turns for DB persistence.
            accumulated_tool_calls: All tool calls across turns for DB persistence.
            content_parts: Content segments with seq numbers for timeline reconstruction.
            model_override: Optional model override for tool execution.
            temperature_override: Optional temperature override.
            max_tokens_override: Optional max tokens override.
            top_p_override: Optional top_p override.
            frequency_penalty_override: Optional frequency penalty override.
            presence_penalty_override: Optional presence penalty override.
            reasoning_effort: Optional reasoning effort override.
            effective_capabilities: Effective capability flags.
            sources: Source metadata for UI.
            request_context: Request context for personalization.
        
        Yields:
            Event: Stream of execution events.
        """
        if not tool_calls:
            return
        
        def _record_context_error(op: str, exc: Exception) -> None:
            errors = context.get_custom_metrics().get("persistence_errors", [])
            if not isinstance(errors, list):
                errors = []
            errors.append({"op": op, "error_type": type(exc).__name__, "error_message": str(exc)})
            context.add_custom_metric("persistence_errors", errors)
        
        # Ensure conversation history exists
        if context.conversation_history is None:
            context.conversation_history = []
        
        # Add assistant message with tool calls to history
        context.conversation_history.append({
            "role": MessageRole.ASSISTANT,
            "content": content,
            "tool_calls": tool_calls,
        })

        # Snapshot conversation history for concurrent tool/sub-agent calls.
        # This prevents concurrent mutation hazards when multiple tools/sub-agents
        # read from the same list while other tasks are running.
        base_conversation_history = list(context.conversation_history)
        
        # Persist assistant message to database (use accumulated values when
        # available so intermediate text from earlier turns is preserved).
        if context.conversation_id and context.parent_call_id is None:
            await self._persist_assistant_message(
                context=context,
                content=accumulated_content or content,
                tool_calls=accumulated_tool_calls or tool_calls,
                content_parts=content_parts,
                model_override=model_override,
                temperature_override=temperature_override,
                max_tokens_override=max_tokens_override,
                top_p_override=top_p_override,
                frequency_penalty_override=frequency_penalty_override,
                presence_penalty_override=presence_penalty_override,
                reasoning_effort=reasoning_effort,
                effective_capabilities=effective_capabilities,
                sources=sources,
                _record_context_error=_record_context_error,
            )
        
        # Set up concurrent execution infrastructure
        event_queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=200)
        tool_results: dict[str, dict[str, Any]] = {}
        expected_tools = len(tool_calls)
        completed_count = 0
        spawned_tasks: list[asyncio.Task[Any]] = []
        
        async def execute_single_tool(tool_call: dict[str, Any]) -> None:
            nonlocal completed_count
            tool_name = (tool_call.get("function") or {}).get("name")
            tool_call_id = tool_call.get("id")
            raw_args = (tool_call.get("function") or {}).get("arguments", "")
            tool_args: dict[str, Any] = {}
            final_result: Any = None
            # Sub-agent content_parts tracking for timeline interleaving on page refresh.
            # Mirrors the content_parts approach used by the main agent in agent.py.
            sub_agent_content_parts: list[dict[str, Any]] = []
            sub_agent_content_buffer = ""
            sub_agent_segment_start_seq: int | None = None
            is_sub_agent_exec = False
            
            try:
                if not tool_name or not tool_call_id:
                    raise ValueError("Malformed tool call (missing id or function.name)")
                
                tool_obj = self.tool_manager.get_tool(tool_name)
                is_sub_agent = tool_name in self.sub_agents
                is_sub_agent_exec = is_sub_agent
                
                tool_args = parse_tool_input_to_args(
                    tool_name=tool_name,
                    raw_input=raw_args,
                    args_model=getattr(tool_obj, "args_schema", None) if tool_obj else None,
                )
                
                # Record execution start in database
                if context.conversation_id:
                    try:
                        exec_type = ExecutionType.SUB_AGENT if is_sub_agent else ExecutionType.TOOL
                        display_obj = tool_obj if tool_obj is not None else self.sub_agents.get(tool_name)
                        display_metadata = None
                        if display_obj:
                            display_metadata = {
                                "icon": getattr(display_obj, "icon", None),
                                "icon_color": getattr(display_obj, "icon_color", None),
                                "animation_type": getattr(display_obj, "animation_type", None),
                                "content_type": getattr(display_obj, "inferred_content_type", None),
                                "display_name": getattr(display_obj, "name", tool_name),
                                "description": getattr(display_obj, "description", None),
                                "source_type": getattr(display_obj, "source_type", None),
                            }
                        # Link to assistant message that requested this tool call
                        asst_message_id = f"msg_asst_{context.call_id}" if context.parent_call_id is None else None
                        await ExecutionService.start_execution(
                            call_id=tool_call_id,
                            conversation_id=context.conversation_id,
                            tool_name=tool_name,
                            execution_type=exec_type,
                            input_data=tool_args,
                            message_id=asst_message_id,
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            call_depth=1,
                            display_metadata=display_metadata,
                            seq=context.next_seq(),
                        )
                    except Exception as e:
                        _record_context_error("ExecutionService.start_execution", e)
                
                # Execute tool or sub-agent
                if tool_obj is not None:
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
                elif is_sub_agent:
                    sub_agent = self.sub_agents[tool_name]
                    runner = sub_agent.run(
                        input=raw_args,
                        call_id=tool_call_id,
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                        stream=context.stream,
                        verbose=context.verbose,
                        conversation_id=context.conversation_id,
                        message_id=context.message_id,
                        conversation_history=list(base_conversation_history),
                        model_override=model_override,
                        temperature_override=temperature_override,
                        request_context=request_context,
                        cancellation_token=context.cancellation_token,
                    )
                else:
                    raise ValueError(f"Unknown tool or sub-agent: {tool_name}")
                
                # Consume events from tool execution
                async for event in runner:
                    # Reassign seq from parent context to ensure global ordering.
                    # Tools/sub-agents create their own ExecutionContext with seq starting at 0,
                    # which would cause their events to appear before the parent's text deltas.
                    # By reassigning seq here, all events have monotonically increasing values.
                    event_with_seq = dataclasses.replace(event, seq=context.next_seq())
                    
                    # Track sub-agent content_parts for timeline interleaving.
                    # Use the ORIGINAL event.seq (sub-agent-internal seq space) so that
                    # content_parts seq values are consistent with child tool_call seq
                    # values stored in the DB (both use the sub-agent's seq counter).
                    if is_sub_agent:
                        if (
                            event.type == EventType.DELTA
                            and event.call_id == tool_call_id
                            and isinstance(event.content, str)
                        ):
                            if not sub_agent_content_buffer:
                                sub_agent_segment_start_seq = event.seq
                            sub_agent_content_buffer += event.content
                        elif (
                            event.type == EventType.START
                            and event.parent_call_id == tool_call_id
                        ):
                            # Child tool/sub-agent starting — flush current text segment
                            if sub_agent_content_buffer:
                                sub_agent_content_parts.append({
                                    "content": sub_agent_content_buffer,
                                    "seq": sub_agent_segment_start_seq,
                                })
                                sub_agent_content_buffer = ""
                                sub_agent_segment_start_seq = None
                    
                    # Approval events always pass through
                    is_approval_event = event_with_seq.type in (
                        EventType.APPROVAL_REQUIRED,
                        EventType.APPROVAL_PENDING,
                        EventType.APPROVAL_APPROVED,
                        EventType.APPROVAL_DENIED,
                        EventType.APPROVAL_MODIFIED,
                        EventType.APPROVAL_TIMEOUT,
                        EventType.APPROVAL_BYPASSED,
                        EventType.APPROVAL_ESCALATED,
                    )
                    if event_queue is not None and (context.verbose or is_approval_event):
                        await event_queue.put(event_with_seq)
                    
                    if event_with_seq.type == EventType.END and isinstance(event_with_seq.content, dict):
                        final_result = event_with_seq.content.get("result")
                    elif event_with_seq.type == EventType.ERROR:
                        final_result = event_with_seq.content
                
                # Flush final text segment for sub-agents
                if is_sub_agent and sub_agent_content_buffer:
                    sub_agent_content_parts.append({
                        "content": sub_agent_content_buffer,
                        "seq": sub_agent_segment_start_seq,
                    })
                
                # Record result
                is_error_result = isinstance(final_result, dict) and "error_message" in final_result
                tool_results[tool_call_id] = {
                    "tool_name": tool_name,
                    "result": final_result if final_result is not None else "",
                    "success": not is_error_result,
                }
            
            except Exception as e:
                safe_call_id = tool_call_id or context.call_id
                safe_tool_name = tool_name or "<unknown>"
                
                error_result: dict[str, Any] = {
                    "error_message": str(e),
                    "error_type": type(e).__name__,
                }
                
                if (retryable := getattr(e, "is_retryable", None)) is not None:
                    error_result["retryable"] = retryable
                
                if tool_call_id:
                    tool_results[tool_call_id] = {
                        "tool_name": safe_tool_name,
                        "result": error_result,
                        "success": False,
                    }
                
                if context.verbose:
                    with contextlib.suppress(Exception):
                        await event_queue.put(
                            Event.error(
                                call_id=safe_call_id,
                                error_message=str(e),
                                error_type=type(e).__name__,
                                parent_call_id=context.call_id,
                                root_call_id=context.root_call_id,
                                metadata=context.metadata,
                                seq=context.next_seq(),
                            )
                        )
            
            finally:
                # Record execution completion
                if context.conversation_id and tool_call_id:
                    try:
                        tool_result_data = tool_results.get(tool_call_id, {})
                        result = tool_result_data.get("result")
                        if isinstance(result, dict):
                            output_data = result
                        elif isinstance(result, str):
                            output_data = {"result": result, "type": "string"}
                        elif result is not None:
                            output_data = {"result": str(result), "type": "other"}
                        else:
                            output_data = None
                        # Include content_parts for sub-agent timeline reconstruction.
                        # These allow the frontend to interleave text segments with tool
                        # call containers on page refresh (mirrors main agent content_parts).
                        if is_sub_agent_exec and sub_agent_content_parts and output_data is not None:
                            output_data["content_parts"] = sub_agent_content_parts
                        await ExecutionService.complete_execution(
                            call_id=tool_call_id,
                            output_data=output_data,
                            error_info={"error_message": str(result)} if not tool_result_data.get("success") else None,
                            status="completed" if tool_result_data.get("success") else "failed",
                        )
                    except Exception as e:
                        _record_context_error("ExecutionService.complete_execution", e)
                
                completed_count += 1
                if completed_count == expected_tools:
                    with contextlib.suppress(Exception):
                        await event_queue.put(None)
        
        # Execute all tools concurrently
        try:
            for tool_call in tool_calls:
                spawned_tasks.append(asyncio.create_task(execute_single_tool(tool_call)))
            
            # Yield events as they come in
            while True:
                event = await event_queue.get()
                if event is None:
                    break
                yield event
        finally:
            # Clean up any running tasks
            for t in spawned_tasks:
                if not t.done():
                    t.cancel()
        
        # Update conversation history with tool results
        for tool_call in tool_calls:
            tool_call_id = tool_call.get("id")
            if not tool_call_id:
                continue
            result = tool_results.get(tool_call_id)
            if result:
                content_for_history = serialize_tool_result(result["result"], result["tool_name"])
                context.conversation_history.append({
                    "role": MessageRole.TOOL,
                    "tool_call_id": tool_call_id,
                    "name": result["tool_name"],
                    "content": content_for_history,
                })
        
        # Prune conversation history if needed
        context.conversation_history = await self.memory_manager.manage_conversation_history(
            context.conversation_history or []
        )
    
    async def _persist_assistant_message(
        self,
        context: ExecutionContext,
        content: str,
        tool_calls: list[dict[str, Any]],
        content_parts: list[dict[str, Any]] | None = None,
        model_override: str | None = None,
        temperature_override: float | None = None,
        max_tokens_override: int | None = None,
        top_p_override: float | None = None,
        frequency_penalty_override: float | None = None,
        presence_penalty_override: float | None = None,
        reasoning_effort: str | None = None,
        effective_capabilities: dict[str, bool] | None = None,
        sources: dict[str, Any] | None = None,
        _record_context_error: Any = None,
    ) -> None:
        """Persist assistant message with tool calls to database."""
        try:
            llm_params_snapshot = self._build_llm_params_snapshot(
                context=context,
                tool_choice="auto",
                model_override=model_override,
                temperature_override=temperature_override,
                max_tokens_override=max_tokens_override,
                top_p_override=top_p_override,
                frequency_penalty_override=frequency_penalty_override,
                presence_penalty_override=presence_penalty_override,
                reasoning_effort=reasoning_effort,
                effective_capabilities=effective_capabilities,
            )
            
            msg_id = f"msg_asst_{context.call_id}"
            existing = await ConversationService.get_message(msg_id)
            
            if existing is None:
                base_meta: dict[str, Any] = {
                    "has_tool_calls": True,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                if content_parts:
                    base_meta["content_parts"] = content_parts
                if sources:
                    try:
                        hierarchy = await ExecutionService.get_execution_hierarchy(context.call_id)
                        normalized = normalize_tool_calls(hierarchy)
                        derived = derive_sources_from_tool_calls(normalized)
                        base_meta["sources"] = merge_sources(sources, derived)
                    except Exception:
                        base_meta["sources"] = sources
                citations = self._extract_citations(content)
                if citations:
                    base_meta["citations"] = citations
                await ConversationService.add_message(
                    conversation_id=context.conversation_id,
                    role=MessageRole.ASSISTANT,
                    content=content,
                    message_id=msg_id,
                    tool_calls=tool_calls,
                    call_depth=0,
                    metadata=base_meta,
                    llm_params=llm_params_snapshot,
                    seq=context.next_seq(),
                    call_id=context.call_id,
                    root_call_id=context.call_id,
                )
            else:
                merged_meta = existing.metadata if isinstance(existing.metadata, dict) else {}
                merged_meta = {**merged_meta, "has_tool_calls": True}
                if content_parts:
                    merged_meta["content_parts"] = content_parts
                if sources:
                    try:
                        hierarchy = await ExecutionService.get_execution_hierarchy(context.call_id)
                        normalized = normalize_tool_calls(hierarchy)
                        derived = derive_sources_from_tool_calls(normalized)
                        merged_meta["sources"] = merge_sources(sources, derived)
                    except Exception:
                        merged_meta["sources"] = sources
                citations = self._extract_citations(content)
                if citations:
                    merged_meta["citations"] = citations
                await ConversationService.update_message(
                    message_id=msg_id,
                    content=content,
                    tool_calls=tool_calls,
                    metadata=merged_meta,
                    llm_params=llm_params_snapshot,
                )
        except Exception as e:
            if _record_context_error:
                _record_context_error("ConversationService.add_assistant_message", e)
