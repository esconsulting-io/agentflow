"""
agent-server/framework/conversation/tool_executor.py

This module provides the core tool execution functionality for the agent framework.
It handles both standard tools and sub-agents.

Key Features:
1. Tool Execution

2. Progress Streaming

3. Sub-Agent Support

4. Result Handling

Usage:
    # Standard tool execution
    tool_response = await tool_executor.execute_tool()

    # Sub-agent execution (same interface)
    sub_agent_response = await tool_executor.execute_tool()

Important Notes:
- Tools can emit progress updates via MessageChunk
- Sub-agents inherit stream handler from parent agent
- ToolExecutor handles both standard and sub-agent progress
- Client can distinguish progress source via call_id and execution metadata
"""

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any, Dict, List
import inspect
from pydantic import ValidationError

from config.error_handling import (
    ToolError,
    ToolExecutionError,
    ToolNotFoundError,
    ToolValidationError,
    ToolRetryFailedError
)

# Framework imports
from framework.streaming.enhanced_logger import get_logger
from framework.models.enums import ExecutionType, ChunkStage, ChunkStatus, VisualTreatment
from framework.models.core_models import ToolResponse, ToolRequest, ErrorInfo, RetryStrategy
from framework.models.stream_models import (
    MessageChunk, 
    ExecutionContext,
    create_error_chunk
)
from framework.utils.serialization import serialize_tool_result
from framework.llm.retry_manager import RetryManager

# Type checking imports
if TYPE_CHECKING:
    from .base_tool import BaseTool

DEFAULT_TOOL_TIMEOUT = 360.0  # Default timeout for tool execution in seconds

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
        self._retry_manager = RetryManager()

    async def cancel_tool(self, tool_execution_id: str) -> bool:
        """
        Attempt to cancel a running tool execution.

        Args:
            tool_execution_id: The ID of the tool execution to cancel (typically the llm_tool_call_id).
        
        Returns:
            True if cancellation was initiated, False otherwise.
        """
        self.logger.warning(f"CANCEL_TOOL CALLED: Attempting to cancel tool execution ID: {tool_execution_id}")
        cancelled = False
        if tool_execution_id in self._cancellation_events:
            self._cancellation_events[tool_execution_id].set()
            self.logger.warning(f"CANCEL_TOOL: Cancellation event set for {tool_execution_id}")
            cancelled = True
        
        if tool_execution_id in self._running_tasks:
            task = self._running_tasks[tool_execution_id]
            if not task.done():
                if task.cancel(): # asyncio.Task.cancel() returns True if successful
                    self.logger.warning(f"CANCEL_TOOL: asyncio.Task cancelled for {tool_execution_id}")
                    cancelled = True
                else:
                    self.logger.warning(f"CANCEL_TOOL: asyncio.Task.cancel() returned False for {tool_execution_id}")
            else:
                 self.logger.debug(f"CANCEL_TOOL: Task for {tool_execution_id} was already done, no explicit cancellation needed.")
        
        if cancelled:
            self.logger.warning(f"CANCEL_TOOL: Cancellation initiated for tool execution ID: {tool_execution_id}")
        else:
            self.logger.warning(f"CANCEL_TOOL: Could not initiate cancellation for tool ID {tool_execution_id} (not found or already completed).")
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

    async def _handle_validation_error(
        self,
        validation_error: ToolError,
        tool_name: str,
        llm_tool_call_id: str,
        execution_context: ExecutionContext
    ) -> ToolResponse:
        """Handle validation errors by streaming error chunk and returning error response."""
        self.logger.warning(f"Validation failed for tool {tool_name}: {validation_error.message}")
        if self.stream_handler:
            error_chunk = create_error_chunk(
                context=execution_context,
                error_message=validation_error.message,
                error_type=type(validation_error).__name__,
                details=validation_error.details
            )
            try:
                await self.stream_handler(error_chunk)
            except Exception as e_stream:
                self.logger.error(f"Error streaming validation error chunk for {tool_name}: {e_stream}")
        
        return ToolResponse(
            name=tool_name,
            call_id=llm_tool_call_id,
            error=ErrorInfo(
                message=validation_error.message,
                type=type(validation_error).__name__,
                details=validation_error.details
            )
        )

    async def _execute_tool_with_timeout(
        self,
        tool_instance: 'BaseTool',
        tool_name: str,
        llm_tool_call_id: str,
        validated_args: Dict[str, Any],
        execution_context: ExecutionContext
    ) -> Any:
        """Execute a tool with timeout and cancellation support."""
        async def actual_tool_execution_func():
            result = await tool_instance.execute(
                args=validated_args,
                conversation_id=execution_context.conversation_id,
                message_id=execution_context.message_id,
                invoking_agent_call_id=execution_context.call_id,
                llm_tool_call_id=llm_tool_call_id,
                stream=True,  # Always stream internally for consistent behavior
                invoking_agent_name=execution_context.execution_name,
                root_call_id=execution_context.root_call_id,
                execution_type=execution_context.execution_type
            )
            return result
            
        # Set up retry configuration
        retry_params = {
            "strategy": tool_instance.retry_strategy or RetryStrategy.NONE,
            "max_retries": tool_instance.max_retries if tool_instance.max_retries is not None else 0,
            "retry_delay": tool_instance.retry_delay if tool_instance.retry_delay is not None else 1.0,
            "backoff_factor": tool_instance.backoff_factor if tool_instance.backoff_factor is not None else 2.0,
            "retry_on_exceptions": tool_instance.retry_on_exceptions,
            "max_retry_time": tool_instance.max_retry_time,
        }
        active_retry_params = {k: v for k, v in retry_params.items() if v is not None or k == 'retry_on_exceptions'} 
        if 'strategy' not in active_retry_params: active_retry_params['strategy'] = RetryStrategy.NONE
        if 'max_retries' not in active_retry_params: active_retry_params['max_retries'] = 0
        retry_config = RetryManager.configure_retry(**active_retry_params)
        
        # Set up cancellation and timeout
        cancellation_event = asyncio.Event()
        self._cancellation_events[llm_tool_call_id] = cancellation_event
        tool_timeout_seconds = getattr(tool_instance, 'timeout', DEFAULT_TOOL_TIMEOUT)
        
        # Check if cancellation event is already set (debugging)
        if cancellation_event.is_set():
            self.logger.warning(f"Cancellation event for '{tool_name}' (ID: {llm_tool_call_id}) is already set before execution!")
        
        # Store task BEFORE creating to avoid race condition
        execution_task = asyncio.create_task(RetryManager.execute_with_retry(actual_tool_execution_func, retry_config))
        self._running_tasks[llm_tool_call_id] = execution_task
        
        timeout_task = asyncio.create_task(asyncio.sleep(tool_timeout_seconds))
        cancellation_wait_task = asyncio.create_task(cancellation_event.wait())
        
        done, pending = await asyncio.wait([execution_task, timeout_task, cancellation_wait_task], return_when=asyncio.FIRST_COMPLETED)
        
        # Cancel pending tasks to clean up resources
        for task_to_cancel in pending:
            task_to_cancel.cancel()
            try: 
                await task_to_cancel
            except asyncio.CancelledError:
                # Expected when cancelling tasks
                pass
            except Exception as e: 
                self.logger.error(f"Exception while awaiting cancelled task: {e}")
        
        # Check which task completed first
        if execution_task in done:
            if execution_task.cancelled(): 
                self.logger.warning(f"Execution task was cancelled for '{tool_name}' (ID: {llm_tool_call_id})")
                raise asyncio.CancelledError(f"Tool {tool_name} (Exec ID: {llm_tool_call_id}) was cancelled by task.cancel().")
            # Get the result - this might be an exception
            try:
                result = await execution_task
                return result
            except asyncio.CancelledError as ce:
                self.logger.warning(f"CancelledError when awaiting execution task for '{tool_name}' (ID: {llm_tool_call_id}): {ce}")
                raise
            except Exception as e:
                self.logger.error(f"Exception from execution task for '{tool_name}' (ID: {llm_tool_call_id}): {e}")
                # Re-raise the original exception from the tool execution
                raise
        elif timeout_task in done:
            self.logger.warning(f"Timeout task completed first for '{tool_name}' (ID: {llm_tool_call_id})")
            execution_task.cancel()
            try: 
                await execution_task 
            except Exception: 
                pass 
            raise TimeoutError(f"Tool {tool_name} (Exec ID: {llm_tool_call_id}) timed out after {tool_timeout_seconds}s.")
        elif cancellation_wait_task in done:
            self.logger.warning(f"Cancellation task completed first for '{tool_name}' (ID: {llm_tool_call_id})")
            execution_task.cancel()
            try: 
                await execution_task
            except Exception: 
                pass
            raise asyncio.CancelledError(f"Tool {tool_name} (Exec ID: {llm_tool_call_id}) was cancelled via API call.")
        else: 
            self.logger.error(f"Unexpected state in tool execution for '{tool_name}' (ID: {llm_tool_call_id})")
            raise ToolExecutionError(f"Unexpected state in tool execution for {tool_name} (Exec ID: {llm_tool_call_id}).")

    async def execute_tool(
        self,
        tool_name: str,
        llm_tool_call_id: str,
        args_str: str,
        conversation_id: str,
        message_id: str,
        agent_call_id: str,
        agent_root_call_id: str,
        invoking_agent_name: str,
    ) -> ToolResponse:
        self.logger.debug(f"Executing tool: {tool_name} (LLM ID: {llm_tool_call_id}) for agent_call_id: {agent_call_id} by agent: {invoking_agent_name}")
        
        # Validate arguments
        validated_args, validation_error = self._validate_tool_arguments(
            tool_name=tool_name, llm_tool_call_id=llm_tool_call_id, args_str=args_str
        )

        # Determine actual execution type based on tool's callable_type
        tool_instance = self.tool_manager.get_tool(tool_name)
        execution_type = ExecutionType.TOOL  # Default fallback
        if tool_instance and hasattr(tool_instance, 'callable_type'):
            execution_type = tool_instance.callable_type
        
        # Create execution context for reuse
        execution_context = ExecutionContext.create(
            conversation_id=conversation_id,
            message_id=message_id,
            execution_type=execution_type,
            execution_name=tool_name,
            call_id=llm_tool_call_id,  # Use tool call ID as the execution call_id
            root_call_id=agent_root_call_id,
            parent_call_id=agent_call_id  # Agent call ID becomes parent
        )
        
        # Handle validation errors
        if validation_error:
            return await self._handle_validation_error(
                validation_error, tool_name, llm_tool_call_id, execution_context
            )

        # Handle tool not found (shouldn't happen after validation)
        if not validated_args:
            err_msg = f"Tool '{tool_name}' not found after validation passed (unexpected)."
            self.logger.error(err_msg)
            if self.stream_handler:
                error_chunk = create_error_chunk(
                    context=execution_context,
                    error_message=err_msg,
                    error_type="ToolNotFoundError"
                )
                try:
                    await self.stream_handler(error_chunk)
                except Exception as e_stream:
                    self.logger.error(f"Error streaming tool not found error chunk for {tool_name}: {e_stream}")
            return ToolResponse(
                name=tool_name,
                call_id=llm_tool_call_id,
                error=ErrorInfo(
                    message=err_msg,
                    type="ToolNotFoundError"
                )
            )

        final_result_for_agent_history: Any = None

        try:
            if self.stream_handler:
                # Send tool start chunk
                start_chunk = MessageChunk.from_context(
                    context=execution_context,
                    stage=ChunkStage.START,
                    display_config={
                        "component_type": "system",
                        "show_in_timeline": False
                    }
                )
                await self.stream_handler(start_chunk)
                
                # Send tool input (arguments) chunk using ToolRequest model
                input_content = ToolRequest(
                    name=tool_name,
                    arguments=validated_args,
                    call_id=llm_tool_call_id,
                    parent_call_id=execution_context.parent_call_id,
                    conversation_id=execution_context.conversation_id
                )
                input_chunk = MessageChunk.from_context(
                    context=execution_context,
                    stage=ChunkStage.INPUT,
                    content=input_content.model_dump(),
                    display_config={
                        "component_type": "json",
                        "title": "Input",
                        "treatment": VisualTreatment.INFO,
                        "expandable": True
                    }
                )
                await self.stream_handler(input_chunk)
            
            result = await self._execute_tool_with_timeout(
                tool_instance=self.tool_manager.get_tool(tool_name), 
                tool_name=tool_name, 
                llm_tool_call_id=llm_tool_call_id, 
                validated_args=validated_args, 
                execution_context=execution_context
            )

            if inspect.isasyncgen(result):
                final_result_for_agent_history = await self._process_streaming_result(
                    result, self.tool_manager.get_tool(tool_name), tool_name, llm_tool_call_id, execution_context
                )
            else:
                final_result_for_agent_history = result
                self.logger.info(f"Tool '{tool_name}' returned direct result. Type: {type(final_result_for_agent_history)}")
            
            if self.stream_handler:
                # Send tool result chunk using ToolResponse model
                tool_end_result_display = serialize_tool_result(final_result_for_agent_history)
                result_content = ToolResponse(
                    name=tool_name,
                    call_id=llm_tool_call_id,
                    result=tool_end_result_display
                )
                result_chunk = MessageChunk.from_context(
                    context=execution_context,
                    stage=ChunkStage.RESULT,
                    status=ChunkStatus.COMPLETED,
                    content=result_content.model_dump(),
                    display_config={
                        "component_type": "json",
                        "title": "Results",
                        "treatment": VisualTreatment.SUCCESS,
                        "expandable": True
                    }
                )
                await self.stream_handler(result_chunk)
                
                # Send tool end chunk
                end_chunk = MessageChunk.from_context(
                    context=execution_context,
                    stage=ChunkStage.END,
                    display_config={
                        "component_type": "system",
                        "show_in_timeline": False
                    }
                )
                await self.stream_handler(end_chunk)

        except ToolRetryFailedError as e_retry:
            self.logger.error(f"Tool '{tool_name}' (Exec ID: {llm_tool_call_id}) failed after all retries: {e_retry.last_exception}", exc_info=False)
            err_msg = f"Tool '{tool_name}' failed after {e_retry.attempts} attempts. Last error: {e_retry.last_exception}"
            error_details_dict = {"message": err_msg, "type": type(e_retry.last_exception).__name__ if e_retry.last_exception else "RetryFailed", "details": str(e_retry.last_exception), "attempts": e_retry.attempts}
            if self.stream_handler:
                error_chunk = create_error_chunk(
                    context=execution_context,
                    error_message=err_msg,
                    error_type=type(e_retry.last_exception).__name__ if e_retry.last_exception else "RetryFailed",
                    details=error_details_dict
                )
                try: await self.stream_handler(error_chunk)
                except Exception as e_stream: self.logger.error(f"Error streaming retry-failed error chunk for {tool_name}: {e_stream}")
            return ToolResponse(
                name=tool_name,
                call_id=llm_tool_call_id,
                error=ErrorInfo(
                    message=err_msg,
                    type=type(e_retry.last_exception).__name__ if e_retry.last_exception else "RetryFailed",
                    details=error_details_dict
                )
            )

        except TimeoutError as e_timeout:
            self.logger.warning(f"Tool '{tool_name}' (Exec ID: {llm_tool_call_id}) timed out: {e_timeout}")
            err_msg = str(e_timeout)
            error_details_dict = {"message": err_msg, "type": "TimeoutError"}
            if self.stream_handler:
                error_chunk = create_error_chunk(
                    context=execution_context,
                    error_message=err_msg,
                    error_type="TimeoutError"
                )
                try: await self.stream_handler(error_chunk)
                except Exception as e_stream: self.logger.error(f"Error streaming timeout error chunk for {tool_name}: {e_stream}")
            return ToolResponse(
                name=tool_name,
                call_id=llm_tool_call_id,
                error=ErrorInfo(
                    message=err_msg,
                    type="TimeoutError",
                    details=error_details_dict
                )
            )

        except asyncio.CancelledError as e_cancel:
            self.logger.info(f"Tool '{tool_name}' (Exec ID: {llm_tool_call_id}) was cancelled: {e_cancel}")
            err_msg = f"Tool '{tool_name}' was cancelled."
            error_details_dict = {"message": err_msg, "type": "CancelledError", "details": str(e_cancel)}
            if self.stream_handler:
                error_chunk = create_error_chunk(
                    context=execution_context,
                    error_message=err_msg,
                    error_type="CancelledError",
                    details=error_details_dict
                )
                try: await self.stream_handler(error_chunk)
                except Exception as e_stream: self.logger.error(f"Error streaming cancellation error chunk for {tool_name}: {e_stream}")
            return ToolResponse(
                name=tool_name,
                call_id=llm_tool_call_id,
                error=ErrorInfo(
                    message=err_msg,
                    type="CancelledError",
                    details=error_details_dict
                )
            )
        
        except Exception as e:
            self.logger.error(f"Error during execution of tool {tool_name}: {e}", exc_info=True)
            err_msg = f"Execution error in tool '{tool_name}': {str(e)}"
            error_details_dict = {"message": err_msg, "type": type(e).__name__, "details": str(e)}
            if self.stream_handler:
                error_chunk = create_error_chunk(
                    context=execution_context,
                    error_message=err_msg,
                    error_type=type(e).__name__,
                    details=error_details_dict
                )
                try:
                    await self.stream_handler(error_chunk)
                except Exception as e_stream:
                    self.logger.error(f"Error streaming execution error chunk for {tool_name}: {e_stream}")
            
            return ToolResponse(
                name=tool_name, 
                call_id=llm_tool_call_id, 
                error=ErrorInfo(
                    message=err_msg,
                    type=type(e).__name__,
                    details=error_details_dict
                )
            )
        finally:
            self._cancellation_events.pop(llm_tool_call_id, None)
            self._running_tasks.pop(llm_tool_call_id, None)

        return ToolResponse(
            name=tool_name,
            call_id=llm_tool_call_id,
            result=final_result_for_agent_history
        )

    async def _process_streaming_result(
        self,
        result: AsyncGenerator,
        tool_instance: 'BaseTool',
        tool_name: str,
        llm_tool_call_id: str,
        execution_context: ExecutionContext
    ) -> Any:
        """Process streaming results from tool execution."""
        # Sub-agents handle their own streaming via inherited stream handler
        is_sub_agent = tool_instance.callable_type == ExecutionType.SUB_AGENT
        current_execution_type = execution_context.execution_type
        
        # Check if tool explicitly declares it streams content
        # This is much simpler than trying to infer from type hints
        streams_content = getattr(tool_instance, 'streams_content', False)
        
        # Only emit content chunks for tools that explicitly stream content
        # Sub-agents handle all their own streaming and should not emit content chunks here
        should_emit_responses = streams_content and not is_sub_agent
        
        self.logger.debug(f"Tool '{tool_name}': streams_content={streams_content}, is_sub_agent={is_sub_agent}, should_emit={should_emit_responses}")
        
        
        accumulated_content = []
        last_yielded_value = None
        final_result_for_agent_history = None
        
        async for yielded_item in result:
            if isinstance(yielded_item, MessageChunk):
                # Handle message chunks (including progress)
                if self.stream_handler:
                    # Forward the chunk directly - it's already in the correct format
                    await self.stream_handler(yielded_item)
                
                # Capture explicit results from result chunks
                if yielded_item.stage == ChunkStage.RESULT and yielded_item.content is not None:
                    # Handle ToolResponse model or direct result data
                    if hasattr(yielded_item.content, 'result'):
                        result_data = yielded_item.content.result
                    elif isinstance(yielded_item.content, dict) and 'result' in yielded_item.content:
                        result_data = yielded_item.content["result"]
                    else:
                        result_data = yielded_item.content
                    
                    if result_data is not None:
                        final_result_for_agent_history = result_data
                        self.logger.debug(f"Tool '{tool_name}': Captured explicit result from result chunk")
                
                # Accumulate content from content chunks
                elif yielded_item.stage == ChunkStage.CONTENT and yielded_item.content is not None:
                    accumulated_content.append(str(yielded_item.content))
                
            elif isinstance(yielded_item, dict):
                # Store last yielded value
                last_yielded_value = yielded_item
                
                # Only emit content chunks for tools that explicitly stream content
                if should_emit_responses and self.stream_handler:
                    dict_content = json.dumps(yielded_item) if not isinstance(yielded_item.get("content"), str) else yielded_item.get("content")
                    if not isinstance(dict_content, str):
                        dict_content = json.dumps(dict_content)
                    
                    chunk = MessageChunk.from_context(
                        context=execution_context,
                        stage=ChunkStage.CONTENT,
                        content=dict_content
                    )
                    await self.stream_handler(chunk)
                    
            elif isinstance(yielded_item, str):
                # Store last yielded value
                last_yielded_value = yielded_item
                
                # Only emit content chunks for tools that explicitly stream content
                if should_emit_responses and self.stream_handler:
                    chunk = MessageChunk.from_context(
                        context=execution_context,
                        stage=ChunkStage.CONTENT,
                        content=yielded_item
                    )
                    await self.stream_handler(chunk)
                    
            else:
                # Handle any other yielded type (e.g., ResearchOutcome, custom result objects)
                if yielded_item is not None:
                    last_yielded_value = yielded_item
        
        # Determine final result based on priority
        if final_result_for_agent_history is None:
            if last_yielded_value is not None:
                final_result_for_agent_history = last_yielded_value
                self.logger.debug(f"Tool '{tool_name}': Using last yielded value as result")
            elif accumulated_content:
                # Join accumulated content for streaming tools
                final_result_for_agent_history = "".join(accumulated_content)
                self.logger.debug(f"Tool '{tool_name}': Using accumulated content as result")
        
        if final_result_for_agent_history is not None:
            result_str = str(final_result_for_agent_history)
            self.logger.info(f"Tool '{tool_name}' completed. Result type: {type(final_result_for_agent_history)}, preview: {result_str[:100]}{'...' if len(result_str) > 100 else ''}")
        else:
            self.logger.warning(f"Tool '{tool_name}' completed but no result was captured for agent history!")
            
        return final_result_for_agent_history

    async def execute_tools_concurrently(
        self,
        tool_calls: List[Dict[str, Any]], # OpenAI format with optional _context
        conversation_id: str,
        message_id: str,
        agent_call_id: str,
        agent_parent_call_id: str | None,
        agent_root_call_id: str,
        invoking_agent_name: str
    ) -> dict[str, Any]:
        """Executes multiple tools concurrently and returns their collated results.
        
        Accepts OpenAI format tool calls with optional _context fields.
        """
        if not tool_calls:
            self.logger.warning("No tool calls to execute")
            return {}
        tasks = []
        # Generate a shared batch ID if multiple tools are invoked concurrently
        batch_id: str | None = f"batch_{uuid.uuid4().hex[:8]}" if len(tool_calls) > 1 else None
        
        for tool_call in tool_calls:
            llm_tc_id = tool_call["id"]
            tool_name = tool_call["function"]["name"]
            args_str = tool_call["function"]["arguments"]
            
            task = self.execute_tool(
                tool_name=tool_name,
                llm_tool_call_id=llm_tc_id,
                args_str=args_str,
                conversation_id=conversation_id,
                message_id=message_id,
                agent_call_id=agent_call_id,
                agent_root_call_id=agent_root_call_id,
                invoking_agent_name=invoking_agent_name
            )
            tasks.append(task)
        
        tool_responses: list[ToolResponse] = await asyncio.gather(*tasks, return_exceptions=True)
        
        results_for_agent_history: dict[str, Any] = {}
        for i, response_or_exc in enumerate(tool_responses):
            # Get the tool call ID from the original tool call
            llm_tool_call_id_for_response = tool_calls[i]["id"]
            tool_name_for_response = tool_calls[i]["function"]["name"]
            
            if isinstance(response_or_exc, ToolResponse):
                if response_or_exc.error:
                    results_for_agent_history[llm_tool_call_id_for_response] = {"error": response_or_exc.error, "error_type": response_or_exc.error.type}
                    self.logger.warning(f"Tool '{tool_name_for_response}' (LLM ID: {llm_tool_call_id_for_response}) failed: {response_or_exc.error.message}")
                else:
                    results_for_agent_history[llm_tool_call_id_for_response] = response_or_exc.result
            elif isinstance(response_or_exc, Exception):
                self.logger.error(f"Tool '{tool_name_for_response}' (LLM ID: {llm_tool_call_id_for_response}) raised an exception during asyncio.gather: {response_or_exc}", exc_info=True)
                results_for_agent_history[llm_tool_call_id_for_response] = {"error": str(response_or_exc), "error_type": type(response_or_exc).__name__}
            else:
                self.logger.error(f"Tool '{tool_name_for_response}' (LLM ID: {llm_tool_call_id_for_response}) returned unexpected type from gather: {type(response_or_exc)}")
                results_for_agent_history[llm_tool_call_id_for_response] = {"error": "Unexpected return type from tool execution", "error_type": "UnknownExecutionError"}

        return results_for_agent_history
