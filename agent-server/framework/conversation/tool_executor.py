"""
agent-server/framework/conversation/tool_executor.py

This module defines the ToolExecutor class, responsible for managing the
lifecycle of tool and sub-agent executions within a conversation. It handles:

1.  Argument Validation: Parses and validates arguments for requested tools
    against their Pydantic schemas before execution.
2.  Concurrent Execution: Manages the concurrent execution of multiple tools,
    supporting both streaming and non-streaming modes.
3.  Streaming & Sub-Agent Handling: For tools that stream results (e.g., sub-agents
    or tools returning an AsyncGenerator), it directly forwards or wraps chunks for the framework.
4.  Error Handling: Provides robust error handling for all stages of tool
    execution, generating standardized error chunks.
5.  Chunk Generation: Creates TOOL_START, TOOL_END, and ERROR chunks to report status and results.

The ToolExecutor is designed to be used by a higher-level orchestrator (like a
BaseAgent) to offload the complexities of the tool execution phase.
"""

import asyncio
import json
from collections.abc import AsyncGenerator
# from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Dict
# from datetime import datetime
# import inspect
# import uuid

from pydantic import ValidationError

from error_handling import (
    ToolError,
    ToolExecutionError,
    ToolNotFoundError,
    ToolValidationError,
    ToolRetryFailedError
)

# Framework imports
from ..enhanced_logger import get_logger
from ..models import CallableType, ChunkType, MessageRole, ToolResponse, StreamChunk, ExecutionLevel, RetryStrategy
from ..utils.serialization import serialize_tool_result
from ..retry_manager import RetryManager

# Type checking imports
if TYPE_CHECKING:
    from ..base_tool import BaseTool

logger = get_logger()

DEFAULT_TOOL_TIMEOUT = 1800.0  # Default timeout for tool execution in seconds (30 minutes for deep research)

class ToolExecutor:
    """
    Tool executor.
    
    Key features:
    - Direct streaming 
    - Enables direct tool invocation
    - Handles retry, cancellation, and timeout for tool executions.
    """
    
    def __init__(self, tool_manager, stream_handler=None):
        """
        Initialize tool executor.
        
        Args:
            tool_manager: ToolManager instance for tool access
            stream_handler: Optional stream handler for chunk output
        """
        self.tool_manager = tool_manager
        self.stream_handler = stream_handler
        self.logger = get_logger()
        self._cancellation_events: Dict[str, asyncio.Event] = {}
        self._running_tasks: Dict[str, asyncio.Task] = {}

    async def cancel_tool(self, tool_execution_id: str) -> bool:
        """
        Attempt to cancel a running tool execution.

        Args:
            tool_execution_id: The ID of the tool execution to cancel (typically the llm_tool_call_id).
        
        Returns:
            True if cancellation was initiated, False otherwise.
        """
        self.logger.info(f"Attempting to cancel tool execution ID: {tool_execution_id}")
        cancelled = False
        if tool_execution_id in self._cancellation_events:
            self._cancellation_events[tool_execution_id].set()
            self.logger.debug(f"Cancellation event set for {tool_execution_id}")
            cancelled = True
        
        if tool_execution_id in self._running_tasks:
            task = self._running_tasks[tool_execution_id]
            if not task.done():
                if task.cancel(): # asyncio.Task.cancel() returns True if successful
                    self.logger.debug(f"asyncio.Task cancelled for {tool_execution_id}")
                    cancelled = True
                else:
                    self.logger.warning(f"asyncio.Task.cancel() returned False for {tool_execution_id}")
            else:
                 self.logger.debug(f"Task for {tool_execution_id} was already done, no explicit cancellation needed.")
        
        if cancelled:
            self.logger.info(f"Cancellation initiated for tool execution ID: {tool_execution_id}")
        else:
            self.logger.warning(f"Could not initiate cancellation for tool ID {tool_execution_id} (not found or already completed).")
        return cancelled

    def _validate_tool_arguments(
        self, tool_name: str, llm_tool_call_id: str, args_str: str
    ) -> tuple[dict[str, Any] | None, ToolError | None]:
        """
        Parses and validates tool arguments against its Pydantic schema.

        If the tool has no args_schema defined, parsed arguments are returned as-is.
        Handles JSON decoding errors, Pydantic validation errors, and other
        unexpected exceptions during parsing or validation.

        Args:
            tool_name: The name of the tool.
            llm_tool_call_id: The original tool_call_id from the LLM request.
            args_str: The JSON string of arguments from the LLM.

        Returns:
            A tuple containing:
            - Validated arguments dictionary (or raw parsed dict if no schema).
            - A ToolError instance if parsing or validation fails, otherwise None.
        """
        args: dict | None = None
        error_instance: ToolError | None = None
        tool: BaseTool | None = self.tool_manager.get_tool(tool_name)

        # --- Find Tool First ---
        if not tool:
            err_msg = f"Tool '{tool_name}' not found in agent's tool manager."
            self.logger.error(
                err_msg,
                extra={"tool_name": tool_name, "llm_tool_call_id": llm_tool_call_id},
            )
            error_instance = ToolNotFoundError(message=err_msg, tool_name=tool_name)
            return None, error_instance  # Return immediately if tool not found

        # --- Parse and Validate ---
        try:
            args = json.loads(args_str) if args_str else {}
            if not isinstance(args, dict):
                raise TypeError(f"Parsed arguments are not a dictionary: {type(args)}")
            self.logger.debug(f"Parsed args for tool '{tool_name}': {args}")

            if tool.args_schema:
                self.logger.debug(
                    f"Validating args for tool '{tool_name}' using schema {tool.args_schema.__name__}"
                )
                validated_model = tool.args_schema.model_validate(args)
                args = validated_model.model_dump()
                self.logger.debug(
                    f"Validation successful for tool '{tool_name}'. Validated args: {args}"
                )
            else:
                # Tool has no defined schema, use parsed arguments as-is.
                self.logger.debug(
                    f"No args_schema for tool '{tool_name}'. Using raw parsed args."
                )

        except json.JSONDecodeError as e:
            err_msg = f"Invalid JSON arguments for tool '{tool_name}': {e}. Input: '{args_str[:100]}...'"
            self.logger.error(
                err_msg,
                extra={"tool_name": tool_name, "llm_tool_call_id": llm_tool_call_id},
            )
            error_instance = ToolValidationError(
                message=err_msg,
                tool_name=tool_name,
                details={"input_args_str": args_str},
            )
            args = None
        except ValidationError as e:
            # Format Pydantic validation error nicely
            error_details = e.errors()
            err_msg = f"Argument validation failed for tool '{tool_name}': {len(error_details)} error(s). Example: Input '{error_details[0]['input']}' for field '{'.'.join(map(str,error_details[0]['loc']))}' - {error_details[0]['msg']}"
            self.logger.error(
                f"Pydantic validation failed for {tool_name}: {e}",
                extra={
                    "tool_name": tool_name,
                    "llm_tool_call_id": llm_tool_call_id,
                    "pydantic_errors": error_details,
                },
            )
            error_instance = ToolValidationError(
                message=err_msg,
                tool_name=tool_name,
                details={"pydantic_errors": error_details, "input_args_str": args_str},
            )
            args = None
        except TypeError as e:
            err_msg = f"Argument parsing type error for tool '{tool_name}': {e}"
            self.logger.error(
                err_msg,
                extra={"tool_name": tool_name, "llm_tool_call_id": llm_tool_call_id},
            )
            # Treat as validation error as the structure/type was wrong
            error_instance = ToolValidationError(
                message=err_msg,
                tool_name=tool_name,
                details={"input_args_str": args_str},
            )
            args = None
        except Exception as e:
            err_msg = f"Unexpected error during argument validation for tool '{tool_name}': {e}"
            self.logger.error(
                err_msg,
                exc_info=True,
                extra={"tool_name": tool_name, "llm_tool_call_id": llm_tool_call_id},
            )
            # Catch-all during validation -> ToolValidationError
            error_instance = ToolValidationError(
                message=err_msg,
                tool_name=tool_name,
                details={"exception_type": type(e).__name__},
            )
            args = None

        return args, error_instance

    async def execute_tool(
        self,
        tool_name: str,
        llm_tool_call_id: str,
        args_str: str,
        conversation_id: str,
        message_id: str,
        agent_call_id: str,
        agent_parent_call_id: str | None,
        agent_root_call_id: str,
        invoking_agent_name: str,
        tool_request_batch_id: str | None = None
    ) -> ToolResponse:
        self.logger.debug(f"Executing tool: {tool_name} (LLM ID: {llm_tool_call_id}) for agent_call_id: {agent_call_id} by agent: {invoking_agent_name}")
        
        validated_args, validation_error = self._validate_tool_arguments(
            tool_name=tool_name, llm_tool_call_id=llm_tool_call_id, args_str=args_str
        )

        current_execution_level = ExecutionLevel.STANDARD_TOOL 
        tool_instance = self.tool_manager.get_tool(tool_name)

        if tool_instance:
            if tool_instance.callable_type == CallableType.SUB_AGENT:
                current_execution_level = ExecutionLevel.SUB_AGENT
        
        if validation_error:
            self.logger.warning(f"Validation failed for tool {tool_name}: {validation_error.message}")
            if self.stream_handler:
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR,
                    role=MessageRole.TOOL,
                    error={"message": validation_error.message, "type": type(validation_error).__name__, "details": validation_error.details},
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, 
                    tool_name=tool_name, tool_call_id=llm_tool_call_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                try:
                    await self.stream_handler(error_chunk)
                except Exception as e_stream:
                    self.logger.error(f"Error streaming validation error chunk for {tool_name}: {e_stream}")
            return ToolResponse(
                name=tool_name, llm_tool_call_id=llm_tool_call_id, error=validation_error.message,
                error_type=type(validation_error).__name__, details=validation_error.details, 
                conversation_id=conversation_id, call_id=agent_call_id 
            )

        if not tool_instance:
            err_msg = f"Tool '{tool_name}' not found after validation passed (unexpected)."
            self.logger.error(err_msg)
            if self.stream_handler:
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR, role=MessageRole.TOOL, error={"message": err_msg, "type": "ToolNotFoundError"},
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=llm_tool_call_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                try:
                    await self.stream_handler(error_chunk)
                except Exception as e_stream:
                    self.logger.error(f"Error streaming tool not found error chunk for {tool_name}: {e_stream}")
            return ToolResponse(name=tool_name, llm_tool_call_id=llm_tool_call_id, error=err_msg, error_type="ToolNotFoundError", conversation_id=conversation_id, call_id=agent_call_id)

        final_result_for_agent_history: Any = None
        tool_icon = getattr(tool_instance, 'icon', None)
        should_stream_to_handler = bool(self.stream_handler)
        current_tool_execution_id = llm_tool_call_id

        try:
            if should_stream_to_handler:
                self.logger.debug(f"Streaming tool_start for {tool_name} (Exec ID: {current_tool_execution_id})")
                start_chunk = StreamChunk(
                    type=ChunkType.TOOL_START, role=MessageRole.TOOL, arguments=validated_args, icon=tool_icon,
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=current_tool_execution_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                self.logger.info(f"🚀 EMITTING TOOL_START CHUNK: {tool_name} (ID: {current_tool_execution_id}) to stream_handler: {self.stream_handler is not None}")
                await self.stream_handler(start_chunk)
            
            retry_params = {
                "strategy": tool_instance.retry_strategy or RetryStrategy.NONE,
                "max_retries": tool_instance.max_retries if tool_instance.max_retries is not None else 0, # Default to 0 if None
                "retry_delay": tool_instance.retry_delay if tool_instance.retry_delay is not None else 1.0,
                "backoff_factor": tool_instance.backoff_factor if tool_instance.backoff_factor is not None else 2.0,
                "retry_on_exceptions": tool_instance.retry_on_exceptions, # Can be None
                "max_retry_time": tool_instance.max_retry_time, # Can be None
            }
            self.logger.debug(f"Tool '{tool_name}' (Exec ID: {current_tool_execution_id}) retry config: {retry_params}")
            
            active_retry_params = {k: v for k, v in retry_params.items() if v is not None or k == 'retry_on_exceptions'} 
            if 'strategy' not in active_retry_params: active_retry_params['strategy'] = RetryStrategy.NONE
            if 'max_retries' not in active_retry_params: active_retry_params['max_retries'] = 0
            retry_config = RetryManager.configure_retry(**active_retry_params)
            async def actual_tool_execution_func():
                self.logger.info(f"🔧 actual_tool_execution_func STARTED for '{tool_name}'")
                # For sub-agent tools, pass the tool_call_id as invoking_agent_call_id so sub-agent can use it as parent_call_id
                # For regular tools, pass the agent_call_id
                if tool_instance.callable_type == CallableType.SUB_AGENT:
                    effective_invoking_agent_call_id = current_tool_execution_id  # Pass tool_call_id for sub-agents
                    self.logger.info(f"Sub-agent tool '{tool_name}': passing tool_call_id '{current_tool_execution_id}' as invoking_agent_call_id")
                else:
                    effective_invoking_agent_call_id = agent_call_id  # Pass agent_call_id for regular tools
                    self.logger.info(f"Regular tool '{tool_name}': passing agent_call_id '{agent_call_id}' as invoking_agent_call_id")
                
                self.logger.info(f"🔧 About to call tool_instance.execute() for '{tool_name}'...")
                self.logger.info(f"🔧 tool_instance type: {type(tool_instance)}")
                self.logger.info(f"🔧 tool_instance.execute method: {tool_instance.execute}")
                self.logger.info(f"🔧 Calling with args: validated_args={list(validated_args.keys())}, conversation_id={conversation_id}, stream={should_stream_to_handler}")
                
                result = await tool_instance.execute(
                    args=validated_args,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    invoking_agent_call_id=effective_invoking_agent_call_id,
                    llm_tool_call_id=current_tool_execution_id,
                    stream=should_stream_to_handler,
                    invoking_agent_name=invoking_agent_name,
                    root_call_id=agent_root_call_id,
                    execution_level=current_execution_level
                )
                self.logger.info(f"🔧 ✅ tool_instance.execute() completed for '{tool_name}'")
                return result
            cancellation_event = asyncio.Event()
            self._cancellation_events[current_tool_execution_id] = cancellation_event
            tool_timeout_seconds = getattr(tool_instance, 'timeout', DEFAULT_TOOL_TIMEOUT)
            self.logger.info(f"🔧 Tool '{tool_name}' timeout configuration: tool_instance.timeout={getattr(tool_instance, 'timeout', 'NOT SET')}, DEFAULT_TOOL_TIMEOUT={DEFAULT_TOOL_TIMEOUT}, using={tool_timeout_seconds}s")
            self.logger.info(f"🔧 About to call RetryManager.execute_with_retry for '{tool_name}'...")
            execution_task = asyncio.create_task(RetryManager.execute_with_retry(actual_tool_execution_func, retry_config))
            self.logger.info(f"🔧 ✅ RetryManager.execute_with_retry task created for '{tool_name}'")
            self._running_tasks[current_tool_execution_id] = execution_task
            timeout_task = asyncio.create_task(asyncio.sleep(tool_timeout_seconds))
            cancellation_wait_task = asyncio.create_task(cancellation_event.wait())
            done, pending = await asyncio.wait([execution_task, timeout_task, cancellation_wait_task], return_when=asyncio.FIRST_COMPLETED)
            for task_to_cancel in pending:
                task_to_cancel.cancel()
                try: await task_to_cancel
                except asyncio.CancelledError: pass
            
            if execution_task in done: # ... (handle execution_task done) ...
                if execution_task.cancelled(): raise asyncio.CancelledError(f"Tool {tool_name} (Exec ID: {current_tool_execution_id}) was cancelled by task.cancel().")
                raw_tool_output = await execution_task
            elif timeout_task in done: # ... (handle timeout) ...
                execution_task.cancel(); # ... (cancel execution) ...
                try: await execution_task 
                except asyncio.CancelledError: pass
                except Exception: pass 
                raise TimeoutError(f"Tool {tool_name} (Exec ID: {current_tool_execution_id}) timed out after {tool_timeout_seconds}s.")
            elif cancellation_wait_task in done: # ... (handle cancellation event) ...
                execution_task.cancel(); # ... (cancel execution) ...
                try: await execution_task
                except asyncio.CancelledError: pass
                except Exception: pass
                raise asyncio.CancelledError(f"Tool {tool_name} (Exec ID: {current_tool_execution_id}) was cancelled via API call.")
            else: raise ToolExecutionError(f"Unexpected state in tool execution for {tool_name} (Exec ID: {current_tool_execution_id}).")

            import inspect, types
            if inspect.isasyncgen(raw_tool_output):
                # Determine if the *original* tool function was declared as an async generator.
                # Prefer direct inspection via `inspect.isasyncgenfunction`; fall back to type hints.
                original_func_returns_async_gen = inspect.isasyncgenfunction(tool_instance.func)

                if not original_func_returns_async_gen:
                    try:
                        # Fallback: inspect return annotation for AsyncGenerator
                        type_hints = get_type_hints(tool_instance.func)
                        return_annotation = type_hints.get('return')
                        if return_annotation is not None:
                            origin = getattr(return_annotation, '__origin__', None)
                            if origin is AsyncGenerator:
                                original_func_returns_async_gen = True
                            elif origin is not None and hasattr(return_annotation, '__args__'):
                                # Handle Union[..., AsyncGenerator]
                                for arg in return_annotation.__args__:
                                    if getattr(arg, '__origin__', None) is AsyncGenerator:
                                        original_func_returns_async_gen = True
                                        break
                    except Exception as e:
                        self.logger.debug(f"Could not inspect return type for tool '{tool_name}': {e}")
                
                # Also check if it's a sub-agent (sub-agents always handle their own streaming)
                is_sub_agent = tool_instance.callable_type == CallableType.SUB_AGENT
                
                # Only tools that are NATIVELY AsyncGenerator (or sub-agents) should handle their own emission
                # Tools that return dict/str should NOT emit - let base agent handle it
                should_emit_responses = original_func_returns_async_gen or is_sub_agent
                
                self.logger.debug(f"Tool '{tool_name}': original_async_gen={original_func_returns_async_gen}, is_sub_agent={is_sub_agent}, should_emit={should_emit_responses}")
                
                async for yielded_item in raw_tool_output:
                    # Import ToolProgressChunk here to avoid circular imports
                    from ..models import ToolProgressChunk
                    
                    if isinstance(yielded_item, ToolProgressChunk):
                        # Handle tool progress chunks specifically
                        if should_stream_to_handler:
                            # Set the tool_call_id if not already set
                            if not yielded_item.tool_call_id:
                                yielded_item.tool_call_id = current_tool_execution_id
                            
                            # Convert ToolProgressChunk to StreamChunk for emission
                            progress_stream_chunk = StreamChunk(
                                type=ChunkType.TOOL_PROGRESS,
                                role=MessageRole.TOOL,
                                content=yielded_item.message,
                                conversation_id=conversation_id,
                                message_id=message_id,
                                call_id=agent_call_id,
                                parent_call_id=agent_parent_call_id,
                                root_call_id=agent_root_call_id,
                                agent_name=invoking_agent_name,
                                execution_level=current_execution_level,
                                tool_name=tool_name,
                                tool_call_id=current_tool_execution_id,
                                tool_request_batch_id=tool_request_batch_id,
                                # Store progress-specific data in agent_metadata
                                agent_metadata={
                                    'phase': yielded_item.phase,
                                    'phase_name': yielded_item.phase_name,
                                    'status': yielded_item.status,
                                    'progress_metadata': yielded_item.metadata
                                }
                            )
                            await self.stream_handler(progress_stream_chunk)
                    elif isinstance(yielded_item, StreamChunk):
                        # Forward StreamChunk directly to the stream handler when appropriate so that
                        # callers (e.g. the chat UI) can receive real-time progress updates from
                        # natively streaming tools such as `deep_research`. Without this forwarding the
                        # tool appears to hang even though it is actively yielding chunks.
                        if should_emit_responses and should_stream_to_handler and not is_sub_agent:
                            # Ensure the chunk carries the correct tool context before emitting.
                            if yielded_item.tool_name is None:
                                yielded_item.tool_name = tool_name
                            if yielded_item.tool_call_id is None:
                                yielded_item.tool_call_id = current_tool_execution_id
                            if yielded_item.execution_level is None:
                                yielded_item.execution_level = current_execution_level
                            # It is important to await the handler to maintain back-pressure.
                            await self.stream_handler(yielded_item)

                        # Collect results for conversation history
                        if yielded_item.type == ChunkType.CONTENT and isinstance(yielded_item.content, str):
                            final_result_for_agent_history = yielded_item.content
                        elif yielded_item.type == ChunkType.TOOL_END and yielded_item.result is not None:
                             final_result_for_agent_history = yielded_item.result
                    elif isinstance(yielded_item, dict):
                        content_str = json.dumps(yielded_item) if not isinstance(yielded_item.get("content"), str) else yielded_item.get("content")
                        if not isinstance(content_str, str): content_str = json.dumps(content_str)
                        
                        # Only emit content chunks for natively AsyncGenerator tools
                        if should_emit_responses and should_stream_to_handler and not is_sub_agent:
                            chunk = StreamChunk(
                                type=ChunkType.CONTENT, role=MessageRole.TOOL, content=content_str,
                                conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                                parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                                agent_name=invoking_agent_name,
                                execution_level=current_execution_level, tool_name=tool_name, tool_call_id=current_tool_execution_id,
                                tool_request_batch_id=tool_request_batch_id
                            )
                            await self.stream_handler(chunk)
                        final_result_for_agent_history = content_str
                    elif isinstance(yielded_item, str):
                        # Only emit content chunks for natively AsyncGenerator tools
                        if should_emit_responses and should_stream_to_handler and not is_sub_agent:
                            chunk = StreamChunk(
                                type=ChunkType.CONTENT, role=MessageRole.TOOL, content=yielded_item,
                                conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                                parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                                agent_name=invoking_agent_name,
                                execution_level=current_execution_level, tool_name=tool_name, tool_call_id=current_tool_execution_id,
                                tool_request_batch_id=tool_request_batch_id
                            )
                            await self.stream_handler(chunk)
                        final_result_for_agent_history = yielded_item
                    else:
                        # Handle any other yielded type (e.g., ResearchOutcome, custom result objects)
                        # This is likely the final result from the tool
                        logger.info(f"Tool '{tool_name}' yielded final result of type: {type(yielded_item)}")
                        final_result_for_agent_history = yielded_item
                        
                        # Don't emit unknown types as content chunks - they should only appear in tool_end chunks
                # Log what we captured as the final result after processing the async generator
                logger.info(f"Tool '{tool_name}' async generator completed. Final result type: {type(final_result_for_agent_history)}, is None: {final_result_for_agent_history is None}")
            else: # Direct, non-streaming result from tool
                final_result_for_agent_history = raw_tool_output
                logger.info(f"Tool '{tool_name}' returned direct result. Type: {type(final_result_for_agent_history)}")
                # Note: Don't send tool results as content chunks since they get concatenated
                # with agent responses. Tool results should only appear in tool_end chunks.
            
            if should_stream_to_handler:
                self.logger.debug(f"Streaming tool_end for {tool_name} (LLM ID: {current_tool_execution_id})")
                tool_end_result_display = serialize_tool_result(final_result_for_agent_history)
                end_chunk = StreamChunk(
                    type=ChunkType.TOOL_END, role=MessageRole.TOOL, result=tool_end_result_display,
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=current_tool_execution_id,
                    is_final_chunk=True,
                    tool_request_batch_id=tool_request_batch_id
                )
                self.logger.info(f"🏁 EMITTING TOOL_END CHUNK: {tool_name} (ID: {current_tool_execution_id}) result: {tool_end_result_display[:100]}")
                await self.stream_handler(end_chunk)

        except ToolRetryFailedError as e_retry:
            self.logger.error(f"Tool '{tool_name}' (Exec ID: {current_tool_execution_id}) failed after all retries: {e_retry.last_exception}", exc_info=False)
            err_msg = f"Tool '{tool_name}' failed after {e_retry.attempts} attempts. Last error: {e_retry.last_exception}"
            error_details_dict = {"message": err_msg, "type": type(e_retry.last_exception).__name__ if e_retry.last_exception else "RetryFailed", "details": str(e_retry.last_exception), "attempts": e_retry.attempts}
            if self.stream_handler:
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR, role=MessageRole.TOOL, error=error_details_dict,
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=current_tool_execution_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                try: await self.stream_handler(error_chunk)
                except Exception as e_stream: self.logger.error(f"Error streaming retry-failed error chunk for {tool_name}: {e_stream}")
            return ToolResponse(name=tool_name, llm_tool_call_id=current_tool_execution_id, error=err_msg, error_type=type(e_retry.last_exception).__name__ if e_retry.last_exception else "RetryFailed", details=error_details_dict, conversation_id=conversation_id, call_id=agent_call_id)

        except TimeoutError as e_timeout:
            self.logger.warning(f"Tool '{tool_name}' (Exec ID: {current_tool_execution_id}) timed out: {e_timeout}")
            err_msg = str(e_timeout)
            error_details_dict = {"message": err_msg, "type": "TimeoutError"}
            if self.stream_handler:
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR, role=MessageRole.TOOL, error=error_details_dict,
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=current_tool_execution_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                try: await self.stream_handler(error_chunk)
                except Exception as e_stream: self.logger.error(f"Error streaming timeout error chunk for {tool_name}: {e_stream}")
            return ToolResponse(name=tool_name, llm_tool_call_id=current_tool_execution_id, error=err_msg, error_type="TimeoutError", conversation_id=conversation_id, call_id=agent_call_id)

        except asyncio.CancelledError as e_cancel:
            self.logger.info(f"Tool '{tool_name}' (Exec ID: {current_tool_execution_id}) was cancelled: {e_cancel}")
            err_msg = f"Tool '{tool_name}' was cancelled."
            error_details_dict = {"message": err_msg, "type": "CancelledError", "details": str(e_cancel)}
            if self.stream_handler:
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR, 
                    role=MessageRole.TOOL, 
                    error=error_details_dict,
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=current_tool_execution_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                try: await self.stream_handler(error_chunk)
                except Exception as e_stream: self.logger.error(f"Error streaming cancellation error chunk for {tool_name}: {e_stream}")
            return ToolResponse(name=tool_name, llm_tool_call_id=current_tool_execution_id, result=None, error=err_msg, error_type="CancelledError", details={"reason": str(e_cancel)}, conversation_id=conversation_id, call_id=agent_call_id)
        
        except Exception as e:
            self.logger.error(f"Error during execution of tool {tool_name}: {e}", exc_info=True)
            err_msg = f"Execution error in tool '{tool_name}': {str(e)}"
            error_details_dict = {"message": err_msg, "type": type(e).__name__, "details": str(e)}
            if self.stream_handler:
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR, role=MessageRole.TOOL, error=error_details_dict,
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=current_tool_execution_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                try:
                    await self.stream_handler(error_chunk)
                except Exception as e_stream:
                    self.logger.error(f"Error streaming execution error chunk for {tool_name}: {e_stream}")
            
            return ToolResponse(
                name=tool_name, llm_tool_call_id=current_tool_execution_id, result=None, error=err_msg, error_type=type(e).__name__, 
                details={"exception_str": str(e)}, conversation_id=conversation_id, call_id=agent_call_id
            )
        finally:
            self._cancellation_events.pop(current_tool_execution_id, None)
            self._running_tasks.pop(current_tool_execution_id, None)
            self.logger.debug(f"Cleaned up cancellation resources for tool exec ID: {current_tool_execution_id}")

        return ToolResponse(
            name=tool_name, result=final_result_for_agent_history, llm_tool_call_id=current_tool_execution_id, 
            conversation_id=conversation_id, call_id=agent_call_id
        )

    async def execute_tools_concurrently(
        self,
        tool_calls: dict[str, dict[str, str]], # Format: {llm_tool_call_id: {"name": str, "arguments": str}}
        conversation_id: str,
        message_id: str,
        agent_call_id: str,
        agent_parent_call_id: str | None,
        agent_root_call_id: str,
        invoking_agent_name: str
    ) -> dict[str, Any]:
        """Executes multiple tools concurrently and returns their collated results."""
        self.logger.debug(f"Executing {len(tool_calls)} tools concurrently for agent_call_id: {agent_call_id}")
        tasks = []
        # Generate a shared batch ID if multiple tools are invoked concurrently
        import uuid
        batch_id: str | None = f"batch_{uuid.uuid4().hex[:8]}" if len(tool_calls) > 1 else None
        for llm_tc_id, tool_info in tool_calls.items():
            task = self.execute_tool(
                tool_name=tool_info["name"],
                llm_tool_call_id=llm_tc_id,
                args_str=tool_info["arguments"],
                conversation_id=conversation_id,
                message_id=message_id,
                agent_call_id=agent_call_id,
                agent_parent_call_id=agent_parent_call_id,
                agent_root_call_id=agent_root_call_id,
                invoking_agent_name=invoking_agent_name,
                tool_request_batch_id=batch_id
            )
            tasks.append(task)
        
        tool_responses: list[ToolResponse] = await asyncio.gather(*tasks, return_exceptions=True)
        
        results_for_agent_history: dict[str, Any] = {}
        for i, response_or_exc in enumerate(tool_responses):
            # Need to find the original llm_tool_call_id for this response
            # This assumes tasks are ordered the same as tool_calls.items()
            llm_tool_call_id_for_response = list(tool_calls.keys())[i]
            tool_name_for_response = tool_calls[llm_tool_call_id_for_response]["name"]
            if isinstance(response_or_exc, ToolResponse):
                if response_or_exc.error:
                    results_for_agent_history[llm_tool_call_id_for_response] = {"error": response_or_exc.error, "error_type": response_or_exc.error_type}
                    self.logger.warning(f"Tool '{tool_name_for_response}' (LLM ID: {llm_tool_call_id_for_response}) failed: {response_or_exc.error}")
                else:
                    results_for_agent_history[llm_tool_call_id_for_response] = response_or_exc.result
                    self.logger.debug(f"Tool '{tool_name_for_response}' (LLM ID: {llm_tool_call_id_for_response}) succeeded.")
            elif isinstance(response_or_exc, Exception):
                self.logger.error(f"Tool '{tool_name_for_response}' (LLM ID: {llm_tool_call_id_for_response}) raised an exception during asyncio.gather: {response_or_exc}", exc_info=True)
                results_for_agent_history[llm_tool_call_id_for_response] = {"error": str(response_or_exc), "error_type": type(response_or_exc).__name__}
            else:
                self.logger.error(f"Tool '{tool_name_for_response}' (LLM ID: {llm_tool_call_id_for_response}) returned unexpected type from gather: {type(response_or_exc)}")
                results_for_agent_history[llm_tool_call_id_for_response] = {"error": "Unexpected return type from tool execution", "error_type": "UnknownExecutionError"}

        self.logger.debug(f"Finished concurrent execution of {len(tool_calls)} tools. {len(results_for_agent_history)} results processed.")
        return results_for_agent_history
