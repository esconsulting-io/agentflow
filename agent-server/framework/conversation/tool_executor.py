"""
agent-server/framework/conversation/tool_executor.py

This module provides the core tool execution functionality for the agent framework.
It handles both standard tools and sub-agents, managing their execution lifecycle
and streaming capabilities.

Key Features:
1. Tool Execution:
   - Validates and executes tools with proper error handling
   - Supports both synchronous and asynchronous tools
   - Handles tool retries and timeouts
   - Manages concurrent tool execution

2. Progress Streaming:
   - Handles ToolProgressChunk updates from both tools and sub-agents
   - Maintains proper tool_call_id and agent_name for UI hierarchy
   - Supports visual treatments and phase status updates
   - Preserves metadata for UI consumption

3. Sub-Agent Support:
   - Executes sub-agents as specialized tools
   - Inherits stream handler from parent agent
   - Handles sub-agent progress updates
   - Maintains proper execution context and hierarchy

4. Result Handling:
   - Captures tool results for agent history
   - Handles different result types (string, dict, custom objects)
   - Manages streaming of tool results
   - Supports error reporting and recovery

Usage:
    # Standard tool execution
    tool_response = await tool_executor.execute_tool(
        tool_name="search",
        llm_tool_call_id="call_123",
        args_str='{"query": "example"}',
        conversation_id="conv_123",
        message_id="msg_123",
        agent_call_id="agent_123",
        agent_parent_call_id=None,
        agent_root_call_id="root_123",
        invoking_agent_name="main_agent"
    )

    # Sub-agent execution (same interface)
    sub_agent_response = await tool_executor.execute_tool(
        tool_name="research_agent",
        llm_tool_call_id="call_456",
        args_str='{"message": "Research topic X"}',
        conversation_id="conv_123",
        message_id="msg_123",
        agent_call_id="agent_123",
        agent_parent_call_id=None,
        agent_root_call_id="root_123",
        invoking_agent_name="main_agent"
    )

Important Notes:
- Tools can emit progress updates via ToolProgressChunk
- Sub-agents inherit stream handler from parent agent
- ToolExecutor handles both standard and sub-agent progress
- Client can distinguish progress source via tool_call_id and agent_name
- Results are captured for agent history in a priority order:
  1. SUB_AGENT_FINAL_RESPONSE (highest priority)
  2. TOOL_END result
  3. CONTENT chunks (for standard tools only)
  4. Other yielded items (lowest priority)
"""

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any, Dict, get_type_hints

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
from ..models import CallableType, ChunkType, MessageRole, ToolResponse, StreamChunk, ExecutionLevel, RetryStrategy, ToolProgressChunk
from ..utils.serialization import serialize_tool_result
from ..retry_manager import RetryManager

# Type checking imports
if TYPE_CHECKING:
    from ..base_tool import BaseTool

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

        try:
            if self.stream_handler:
                self.logger.debug(f"Streaming tool_start for {tool_name} (Exec ID: {llm_tool_call_id})")
                start_chunk = StreamChunk(
                    type=ChunkType.TOOL_START, role=MessageRole.TOOL, arguments=validated_args, 
                    icon=getattr(tool_instance, 'icon', None),
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=llm_tool_call_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                self.logger.info(f"🚀 EMITTING TOOL_START CHUNK: {tool_name} (ID: {llm_tool_call_id}) to stream_handler: {self.stream_handler is not None}")
                await self.stream_handler(start_chunk)
            
            retry_params = {
                "strategy": tool_instance.retry_strategy or RetryStrategy.NONE,
                "max_retries": tool_instance.max_retries if tool_instance.max_retries is not None else 0, # Default to 0 if None
                "retry_delay": tool_instance.retry_delay if tool_instance.retry_delay is not None else 1.0,
                "backoff_factor": tool_instance.backoff_factor if tool_instance.backoff_factor is not None else 2.0,
                "retry_on_exceptions": tool_instance.retry_on_exceptions, # Can be None
                "max_retry_time": tool_instance.max_retry_time, # Can be None
            }
            self.logger.debug(f"Tool '{tool_name}' (Exec ID: {llm_tool_call_id}) retry config: {retry_params}")
            
            active_retry_params = {k: v for k, v in retry_params.items() if v is not None or k == 'retry_on_exceptions'} 
            if 'strategy' not in active_retry_params: active_retry_params['strategy'] = RetryStrategy.NONE
            if 'max_retries' not in active_retry_params: active_retry_params['max_retries'] = 0
            retry_config = RetryManager.configure_retry(**active_retry_params)
            async def actual_tool_execution_func():
                self.logger.info(f"🔧 actual_tool_execution_func STARTED for '{tool_name}'")
                # For sub-agent tools, pass the tool_call_id as invoking_agent_call_id so sub-agent can use it as parent_call_id
                # For regular tools, pass the agent_call_id
                if tool_instance.callable_type == CallableType.SUB_AGENT:
                    effective_invoking_agent_call_id = llm_tool_call_id  # Pass tool_call_id for sub-agents
                    self.logger.info(f"Sub-agent tool '{tool_name}': passing tool_call_id '{llm_tool_call_id}' as invoking_agent_call_id")
                else:
                    effective_invoking_agent_call_id = agent_call_id  # Pass agent_call_id for regular tools
                    self.logger.info(f"Regular tool '{tool_name}': passing agent_call_id '{agent_call_id}' as invoking_agent_call_id")
                
                self.logger.info(f"🔧 About to call tool_instance.execute() for '{tool_name}'...")
                self.logger.info(f"🔧 tool_instance type: {type(tool_instance)}")
                self.logger.info(f"🔧 tool_instance.execute method: {tool_instance.execute}")
                self.logger.info(f"🔧 Calling with args: validated_args={list(validated_args.keys())}, conversation_id={conversation_id}, stream={self.stream_handler is not None}")
                
                result = await tool_instance.execute(
                    args=validated_args,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    invoking_agent_call_id=effective_invoking_agent_call_id,
                    llm_tool_call_id=llm_tool_call_id,
                    stream=self.stream_handler is not None,
                    invoking_agent_name=invoking_agent_name,
                    root_call_id=agent_root_call_id,
                    execution_level=current_execution_level
                )
                self.logger.info(f"🔧 ✅ tool_instance.execute() completed for '{tool_name}'")
                return result
            cancellation_event = asyncio.Event()
            self._cancellation_events[llm_tool_call_id] = cancellation_event
            tool_timeout_seconds = getattr(tool_instance, 'timeout', DEFAULT_TOOL_TIMEOUT)
            self.logger.info(f"🔧 Tool '{tool_name}' timeout configuration: tool_instance.timeout={getattr(tool_instance, 'timeout', 'NOT SET')}, DEFAULT_TOOL_TIMEOUT={DEFAULT_TOOL_TIMEOUT}, using={tool_timeout_seconds}s")
            self.logger.info(f"🔧 About to call RetryManager.execute_with_retry for '{tool_name}'...")
            execution_task = asyncio.create_task(RetryManager.execute_with_retry(actual_tool_execution_func, retry_config))
            self.logger.info(f"🔧 ✅ RetryManager.execute_with_retry task created for '{tool_name}'")
            self._running_tasks[llm_tool_call_id] = execution_task
            timeout_task = asyncio.create_task(asyncio.sleep(tool_timeout_seconds))
            cancellation_wait_task = asyncio.create_task(cancellation_event.wait())
            done, pending = await asyncio.wait([execution_task, timeout_task, cancellation_wait_task], return_when=asyncio.FIRST_COMPLETED)
            for task_to_cancel in pending:
                task_to_cancel.cancel()
                try: await task_to_cancel
                except asyncio.CancelledError: pass
            
            if execution_task in done: # ... (handle execution_task done) ...
                if execution_task.cancelled(): raise asyncio.CancelledError(f"Tool {tool_name} (Exec ID: {llm_tool_call_id}) was cancelled by task.cancel().")
                raw_tool_output = await execution_task
            elif timeout_task in done: # ... (handle timeout) ...
                execution_task.cancel(); # ... (cancel execution) ...
                try: await execution_task 
                except asyncio.CancelledError: pass
                except Exception: pass 
                raise TimeoutError(f"Tool {tool_name} (Exec ID: {llm_tool_call_id}) timed out after {tool_timeout_seconds}s.")
            elif cancellation_wait_task in done: # ... (handle cancellation event) ...
                execution_task.cancel(); # ... (cancel execution) ...
                try: await execution_task
                except asyncio.CancelledError: pass
                except Exception: pass
                raise asyncio.CancelledError(f"Tool {tool_name} (Exec ID: {llm_tool_call_id}) was cancelled via API call.")
            else: raise ToolExecutionError(f"Unexpected state in tool execution for {tool_name} (Exec ID: {llm_tool_call_id}).")

            import inspect
            if inspect.isasyncgen(raw_tool_output):
                # Sub-agents handle their own streaming via inherited stream handler
                is_sub_agent = tool_instance.callable_type == CallableType.SUB_AGENT
                
                # Check if the original function was declared as async generator
                # Sub-agents should never emit content chunks (they handle their own streaming)
                # Regular async generator tools should emit content chunks
                original_func_returns_async_gen = inspect.isasyncgenfunction(tool_instance.func)
                
                # For complex type hints, fallback to type annotation inspection
                if not original_func_returns_async_gen and not is_sub_agent:
                    try:
                        type_hints = get_type_hints(tool_instance.func)
                        return_annotation = type_hints.get('return')
                        if return_annotation is not None:
                            origin = getattr(return_annotation, '__origin__', None)
                            if origin is AsyncGenerator:
                                original_func_returns_async_gen = True
                            elif origin is not None and hasattr(return_annotation, '__args__'):
                                # Handle Union[..., AsyncGenerator] type hints
                                for arg in return_annotation.__args__:
                                    if getattr(arg, '__origin__', None) is AsyncGenerator:
                                        original_func_returns_async_gen = True
                                        break
                    except Exception as e:
                        self.logger.debug(f"Could not inspect return type for tool '{tool_name}': {e}")
                
                # Only native async generator tools should emit content chunks
                # Sub-agents handle all their own streaming and should not emit content chunks here
                should_emit_responses = original_func_returns_async_gen and not is_sub_agent
                
                self.logger.debug(f"Tool '{tool_name}': original_async_gen={original_func_returns_async_gen}, is_sub_agent={is_sub_agent}, should_emit={should_emit_responses}")
                
                async for yielded_item in raw_tool_output:
                    if isinstance(yielded_item, ToolProgressChunk):
                        # Handle tool progress chunks specifically
                        if self.stream_handler:
                            # Create a copy to avoid mutating the original chunk
                            progress_chunk = ToolProgressChunk(
                                type=yielded_item.type,
                                tool_call_id=yielded_item.tool_call_id or llm_tool_call_id,
                                phase=yielded_item.phase,
                                phase_name=yielded_item.phase_name,
                                status=yielded_item.status,
                                visual=yielded_item.visual,
                                message=yielded_item.message,
                                metadata=yielded_item.metadata,
                                agent_name=invoking_agent_name
                            )
                            await self.stream_handler(progress_chunk)

                    elif isinstance(yielded_item, StreamChunk):
                        # ToolExecutor only collects results for agent history - no UI forwarding
                        # All UI streaming is handled by sub-agent's inherited stream handler
                        if yielded_item.type == ChunkType.SUB_AGENT_FINAL_RESPONSE and isinstance(yielded_item.content, str):
                            # SUB_AGENT_FINAL_RESPONSE always takes precedence as the definitive final answer
                            final_result_for_agent_history = yielded_item.content
                            self.logger.debug(f"Tool '{tool_name}': Captured SUB_AGENT_FINAL_RESPONSE for agent history: {yielded_item.content[:100]}...")
                        elif yielded_item.type == ChunkType.TOOL_END and yielded_item.result is not None:
                            # TOOL_END has high priority but can be overridden by CONTENT chunks for regular tools
                            if final_result_for_agent_history is None or not is_sub_agent:
                                final_result_for_agent_history = yielded_item.result
                                self.logger.debug(f"Tool '{tool_name}': Captured TOOL_END result for agent history: {str(yielded_item.result)[:100]}...")
                        elif yielded_item.type == ChunkType.CONTENT and yielded_item.content is not None and not is_sub_agent:
                            # For regular tools, CONTENT chunks have high priority (represent properly formatted results)
                            # They can override earlier dict/string captures but not SUB_AGENT_FINAL_RESPONSE
                            # Try to parse JSON content back to original format if possible
                            try:
                                # If content is JSON string, try to parse it back to dict/object
                                if isinstance(yielded_item.content, str) and yielded_item.content.strip().startswith(('{', '[')):
                                    final_result_for_agent_history = json.loads(yielded_item.content)
                                else:
                                    final_result_for_agent_history = yielded_item.content
                            except json.JSONDecodeError:
                                # If parsing fails, use string content as-is
                                final_result_for_agent_history = yielded_item.content
                            self.logger.debug(f"Tool '{tool_name}': Captured CONTENT chunk for agent history: {str(final_result_for_agent_history)[:100]}...")
                        
                    elif isinstance(yielded_item, dict):
                        # Convert dict to string for content chunks and result capture
                        dict_content = json.dumps(yielded_item) if not isinstance(yielded_item.get("content"), str) else yielded_item.get("content")
                        if not isinstance(dict_content, str):
                            dict_content = json.dumps(dict_content)
                        
                        # Only emit content chunks for natively AsyncGenerator tools
                        if should_emit_responses and self.stream_handler and not is_sub_agent:
                            chunk = StreamChunk(
                                type=ChunkType.CONTENT, role=MessageRole.TOOL, content=dict_content,
                                conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                                parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                                agent_name=invoking_agent_name,
                                execution_level=current_execution_level, tool_name=tool_name, tool_call_id=llm_tool_call_id,
                                tool_request_batch_id=tool_request_batch_id
                            )
                            await self.stream_handler(chunk)
                        
                        # Low priority capture - only if no higher priority results exist
                        if final_result_for_agent_history is None:
                            final_result_for_agent_history = dict_content
                            self.logger.debug(f"Tool '{tool_name}': Captured dict result for agent history: {dict_content[:100]}...")
                            
                    elif isinstance(yielded_item, str):
                        # Only emit content chunks for natively AsyncGenerator tools
                        if should_emit_responses and self.stream_handler and not is_sub_agent:
                            chunk = StreamChunk(
                                type=ChunkType.CONTENT, role=MessageRole.TOOL, content=yielded_item,
                                conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                                parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                                agent_name=invoking_agent_name,
                                execution_level=current_execution_level, tool_name=tool_name, tool_call_id=llm_tool_call_id,
                                tool_request_batch_id=tool_request_batch_id
                            )
                            await self.stream_handler(chunk)
                        
                        # Low priority capture - only if no higher priority results exist
                        if final_result_for_agent_history is None:
                            final_result_for_agent_history = yielded_item
                            self.logger.debug(f"Tool '{tool_name}': Captured string result for agent history: {yielded_item[:100]}...")
                            
                    else:
                        # Handle any other yielded type (e.g., ResearchOutcome, custom result objects)
                        # Low priority capture - only if no higher priority results exist
                        if final_result_for_agent_history is None and yielded_item is not None:
                            final_result_for_agent_history = yielded_item
                            self.logger.debug(f"Tool '{tool_name}': Captured other result of type {type(yielded_item)} for agent history: {str(yielded_item)[:100]}...")
                        
                        # Don't emit unknown types as content chunks - they should only appear in tool_end chunks
                # Log what we captured as the final result after processing the async generator
                if final_result_for_agent_history is not None:
                    result_str = str(final_result_for_agent_history)
                    self.logger.info(f"Tool '{tool_name}' async generator completed. Final result type: {type(final_result_for_agent_history)}, preview: {result_str[:100]}{'...' if len(result_str) > 100 else ''}")
                else:
                    self.logger.warning(f"Tool '{tool_name}' async generator completed but no meaningful result was captured for agent history!")
            else: # Direct, non-streaming result from tool
                final_result_for_agent_history = raw_tool_output
                self.logger.info(f"Tool '{tool_name}' returned direct result. Type: {type(final_result_for_agent_history)}")
                # Note: Don't send tool results as content chunks since they get concatenated
                # with agent responses. Tool results should only appear in tool_end chunks.
            
            if self.stream_handler:
                self.logger.debug(f"Streaming tool_end for {tool_name} (LLM ID: {llm_tool_call_id})")
                tool_end_result_display = serialize_tool_result(final_result_for_agent_history)
                end_chunk = StreamChunk(
                    type=ChunkType.TOOL_END, role=MessageRole.TOOL, result=tool_end_result_display,
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=llm_tool_call_id,
                    is_final_chunk=True,
                    tool_request_batch_id=tool_request_batch_id
                )
                self.logger.info(f"🏁 EMITTING TOOL_END CHUNK: {tool_name} (ID: {llm_tool_call_id}) result: {tool_end_result_display[:100]}")
                await self.stream_handler(end_chunk)

        except ToolRetryFailedError as e_retry:
            self.logger.error(f"Tool '{tool_name}' (Exec ID: {llm_tool_call_id}) failed after all retries: {e_retry.last_exception}", exc_info=False)
            err_msg = f"Tool '{tool_name}' failed after {e_retry.attempts} attempts. Last error: {e_retry.last_exception}"
            error_details_dict = {"message": err_msg, "type": type(e_retry.last_exception).__name__ if e_retry.last_exception else "RetryFailed", "details": str(e_retry.last_exception), "attempts": e_retry.attempts}
            if self.stream_handler:
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR, role=MessageRole.TOOL, error=error_details_dict,
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=llm_tool_call_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                try: await self.stream_handler(error_chunk)
                except Exception as e_stream: self.logger.error(f"Error streaming retry-failed error chunk for {tool_name}: {e_stream}")
            return ToolResponse(name=tool_name, llm_tool_call_id=llm_tool_call_id, error=err_msg, error_type=type(e_retry.last_exception).__name__ if e_retry.last_exception else "RetryFailed", details=error_details_dict, conversation_id=conversation_id, call_id=agent_call_id)

        except TimeoutError as e_timeout:
            self.logger.warning(f"Tool '{tool_name}' (Exec ID: {llm_tool_call_id}) timed out: {e_timeout}")
            err_msg = str(e_timeout)
            error_details_dict = {"message": err_msg, "type": "TimeoutError"}
            if self.stream_handler:
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR, role=MessageRole.TOOL, error=error_details_dict,
                    conversation_id=conversation_id, message_id=message_id, call_id=agent_call_id,
                    parent_call_id=agent_parent_call_id, root_call_id=agent_root_call_id,
                    agent_name=invoking_agent_name,
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=llm_tool_call_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                try: await self.stream_handler(error_chunk)
                except Exception as e_stream: self.logger.error(f"Error streaming timeout error chunk for {tool_name}: {e_stream}")
            return ToolResponse(name=tool_name, llm_tool_call_id=llm_tool_call_id, error=err_msg, error_type="TimeoutError", conversation_id=conversation_id, call_id=agent_call_id)

        except asyncio.CancelledError as e_cancel:
            self.logger.info(f"Tool '{tool_name}' (Exec ID: {llm_tool_call_id}) was cancelled: {e_cancel}")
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
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=llm_tool_call_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                try: await self.stream_handler(error_chunk)
                except Exception as e_stream: self.logger.error(f"Error streaming cancellation error chunk for {tool_name}: {e_stream}")
            return ToolResponse(name=tool_name, llm_tool_call_id=llm_tool_call_id, result=None, error=err_msg, error_type="CancelledError", details={"reason": str(e_cancel)}, conversation_id=conversation_id, call_id=agent_call_id)
        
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
                    execution_level=current_execution_level, tool_name=tool_name, tool_call_id=llm_tool_call_id,
                    tool_request_batch_id=tool_request_batch_id
                )
                try:
                    await self.stream_handler(error_chunk)
                except Exception as e_stream:
                    self.logger.error(f"Error streaming execution error chunk for {tool_name}: {e_stream}")
            
            return ToolResponse(
                name=tool_name, llm_tool_call_id=llm_tool_call_id, result=None, error=err_msg, error_type=type(e).__name__, 
                details={"exception_str": str(e)}, conversation_id=conversation_id, call_id=agent_call_id
            )
        finally:
            self._cancellation_events.pop(llm_tool_call_id, None)
            self._running_tasks.pop(llm_tool_call_id, None)
            self.logger.debug(f"Cleaned up cancellation resources for tool exec ID: {llm_tool_call_id}")

        return ToolResponse(
            name=tool_name, result=final_result_for_agent_history, llm_tool_call_id=llm_tool_call_id, 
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
