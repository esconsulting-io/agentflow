"""
agent-server/framework/conversation/tool_executor.py

This module defines the ToolExecutor class, responsible for managing the
lifecycle of tool and sub-agent executions within a conversation. It handles:

1.  Argument Validation: Parses and validates arguments for requested tools
    against their Pydantic schemas before execution.
2.  Concurrent Execution: Manages the concurrent execution of multiple tools,
    supporting both streaming and non-streaming modes.
3.  Streaming & Sub-Agent Handling: For tools that stream results (e.g., sub-agents
    returning an AsyncGenerator), it utilizes a SubAgentStreamProcessor to adapt
    the sub-agent's output into standardized chunks for the framework.
4.  Error Handling: Provides robust error handling for all stages of tool
    execution, including validation failures, execution errors, and issues
    during stream processing. It generates standardized error chunks.
5.  Chunk Generation: Creates and queues standardized chunks (tool_start,
    tool_end, error, etc.) to report the status and results of tool executions.

The ToolExecutor is designed to be used by a higher-level orchestrator (like a
ConversationManager or an agent) to offload the complexities of the tool
execution phase.
"""

import asyncio
import json
from collections.abc import AsyncGenerator
from asyncio import Queue
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from enum import Enum

from pydantic import ValidationError

from error_handling import (
    FrameworkError,
    ToolError,
    ToolExecutionError,
    ToolNotFoundError,
    ToolValidationError,
)

# Framework imports
from ..enhanced_logger import get_logger
from ..models import CallableType, ChunkType, ErrorOrigin, MessageRole, ToolResponse
from ..openai_utils import create_error_chunk
from ..utils.serialization import serialize_tool_result
from .stream_processor import SubAgentFinalStatus, SubAgentStreamProcessor

# Type checking imports
if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageToolCall

    from ..base_agent import BaseAgent
    from ..base_tool import BaseTool

logger = get_logger()


class ToolExecutor:
    """
    Handles the execution of tools and sub-agents requested by the LLM.

    Manages argument validation via Pydantic, concurrent execution,
    error handling, and interaction with stream processors for sub-agents.
    Uses asyncio.Queue for managing tasks and channeling streaming results.
    """

    def __init__(
        self,
        agent: "BaseAgent",
        conversation_id: str,
        context_creator: Callable[..., dict[str, Any]],
    ):
        """
        Initializes the ToolExecutor.

        Args:
            agent: The BaseAgent instance that owns this ToolExecutor.
            conversation_id: The ID of the current conversation.
            context_creator: A callable (e.g., from ConversationManager) used to 
                             create execution_context for generated chunks.
        """
        if not hasattr(agent, "tool_manager"):
            raise TypeError("Agent instance must have a 'tool_manager' attribute.")
        if not hasattr(agent, "call_tool"):
            raise TypeError("Agent instance must have a 'call_tool' method.")

        self.agent = agent
        self.conversation_id = conversation_id
        self._create_execution_context = context_creator
        self.logger = logger
        self.logger.debug("ToolExecutor initialized.")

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
        tool: BaseTool | None = self.agent.tool_manager.get_tool(tool_name)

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

    async def _prepare_non_streaming_tasks(
        self,
        tool_calls: list["ChatCompletionMessageToolCall"],
        parent_run_execution_id: str | None,
    ) -> tuple[list[ToolResponse], dict[str, asyncio.Task]]:
        """
        Validates arguments and prepares asyncio tasks for non-streaming tool calls.

        This method handles the "Task Creation Phase (with Pre-validation)".
        It iterates through tool_calls, validates arguments, and either creates
        an asyncio.Task for successful validations or an error ToolResponse
        for validation failures.

        Args:
            tool_calls: List of tool calls from the LLM.
            parent_run_execution_id: The execution ID of the parent run.

        Returns:
            A tuple containing:
                - A list of ToolResponse objects for any tools that failed validation.
                - A dictionary mapping llm_tool_call_id to the created asyncio.Task
                  for tools that passed validation.
        """
        initial_error_responses: list[ToolResponse] = []
        tasks_to_run: dict[str, asyncio.Task] = {}

        for tool_call in tool_calls:
            tool_name = tool_call.function.name
            llm_tool_call_id = tool_call.id
            args_str = tool_call.function.arguments

            validated_args, validation_error = self._validate_tool_arguments(
                tool_name=tool_name,
                llm_tool_call_id=llm_tool_call_id,
                args_str=args_str,
            )

            if validation_error:
                self.logger.warning(
                    f"Validation failed for non-streaming tool '{tool_name}' (LLM ID: {llm_tool_call_id}): {validation_error}"
                )
                initial_error_responses.append(
                    ToolResponse(
                        name=tool_name,
                        error=validation_error.message,
                        error_type=type(validation_error).__name__,
                        details=validation_error.details,
                        conversation_id=self.conversation_id,
                        llm_tool_call_id=llm_tool_call_id
                    )
                )
                continue

            if validated_args is None:
                err_msg = f"Internal validation error: Validated args are None but no error for tool '{tool_name}'."
                initial_error_responses.append(
                    ToolResponse(
                        name=tool_name,
                        error=err_msg,
                        error_type="InternalValidationError",
                        conversation_id=self.conversation_id,
                        llm_tool_call_id=llm_tool_call_id
                    )
                )
                continue
            
            try:
                task = asyncio.create_task(
                    self.agent.call_tool(
                        tool_name=tool_name,
                        validated_args=validated_args,
                        tool_call_id=llm_tool_call_id,
                        parent_execution_id=parent_run_execution_id,
                        conversation_id=self.conversation_id,
                        stream=False,
                    ),
                    name=f"non_streaming_tool_{llm_tool_call_id}",
                )
                tasks_to_run[llm_tool_call_id] = task
                self.logger.debug(
                    f"Created non-streaming task for '{tool_name}' (LLM ID: {llm_tool_call_id})"
                )
            except Exception as e:
                err_msg = f"Failed to create task for tool '{tool_name}' post-validation: {e}"
                initial_error_responses.append(
                    ToolResponse(
                        name=tool_name,
                        error=err_msg,
                        error_type=type(e).__name__,
                        conversation_id=self.conversation_id,
                        llm_tool_call_id=llm_tool_call_id
                    )
                )
        
        self.logger.debug(f"Prepared {len(tasks_to_run)} non-streaming tasks, found {len(initial_error_responses)} validation errors.")
        return initial_error_responses, tasks_to_run

    def _process_gathered_non_streaming_results(
        self,
        gathered_task_results: list[Any], # Results from asyncio.gather
        task_llm_ids: list[str], # llm_tool_call_ids corresponding to gathered_task_results
        llm_tool_call_details: dict[str, "ChatCompletionMessageToolCall"],
    ) -> tuple[list[ToolResponse], bool]:
        """
        Processes the results from asyncio.gather for non-streaming tool calls.

        This method handles the "Result Processing Phase". It iterates through the
        gathered results, constructs ToolResponse objects for successes or errors,
        and determines if any tool succeeded.

        Args:
            gathered_task_results: The list of results (or exceptions) from asyncio.gather.
            task_llm_ids: A list of llm_tool_call_ids, in the same order as gathered_task_results.
            llm_tool_call_details: A dictionary mapping llm_tool_call_id to the original
                                   ChatCompletionMessageToolCall object.

        Returns:
            A tuple containing:
                - A list of processed ToolResponse objects.
                - A boolean indicating if at least one tool execution was successful.
        """
        processed_responses: list[ToolResponse] = []
        any_tool_succeeded_in_gather = False # Renamed for clarity within this scope

        for llm_tool_call_id, gather_result in zip(task_llm_ids, gathered_task_results):
            tool_name = llm_tool_call_details[llm_tool_call_id].function.name
            tool_response: ToolResponse | None = None # Initialize here
            # execution_id might be extracted from successful results or errors if they carry it
            current_execution_id: str | None = None 

            try:
                if isinstance(gather_result, Exception):
                    self.logger.error(
                        f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}) execution failed with exception: {gather_result}",
                        exc_info=isinstance(gather_result, Exception), # Log stack trace if it's an exception
                    )
                    error_message = str(gather_result)
                    error_type_str = type(gather_result).__name__
                    error_details = None

                    # Extract details if it's a known FrameworkError or ToolError
                    if isinstance(gather_result, (FrameworkError, ToolError)):
                        error_message = gather_result.message or error_message
                        error_details = getattr(gather_result, 'details', None)
                        # Attempt to get execution_id if the error object carries it (e.g., from CallTracker)
                        current_execution_id = getattr(gather_result, 'execution_id', None)


                    tool_response = ToolResponse(
                        name=tool_name,
                        result=None, # Explicitly None for error cases
                        error=error_message,
                        error_type=error_type_str,
                        execution_id=current_execution_id, # Include if found
                        llm_tool_call_id=llm_tool_call_id,
                        conversation_id=self.conversation_id,
                        details=error_details,
                    )
                # Assuming self.agent.call_tool (non-streaming, successful) 
                # now directly returns a ToolResponse object where ToolResponse.execution_id 
                # (or ToolResponse.call_id) is the relevant internal execution ID.
                elif isinstance(gather_result, ToolResponse):
                    tool_response = gather_result
                    
                    # Ensure llm_tool_call_id and conversation_id are set from ToolExecutor's context
                    tool_response.llm_tool_call_id = llm_tool_call_id 
                    tool_response.conversation_id = self.conversation_id

                    # The execution_id (or call_id) should have been set by self.agent.call_tool
                    # within the returned ToolResponse object. BaseAgent.call_tool populates
                    # the 'call_id' field of ToolResponse with the internal execution ID.
                    # Using tool_response.call_id for logging the execution ID.
                    
                    if not tool_response.error:
                        any_tool_succeeded_in_gather = True
                        self.logger.debug(
                            f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}, ExecID: {tool_response.call_id}) completed successfully."
                        )
                    else: # ToolResponse itself indicates an error
                         self.logger.warning(
                            f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}, ExecID: {tool_response.call_id}) returned a ToolResponse with error: Type={tool_response.error_type}, Error={tool_response.error}"
                        )

                else: # Unexpected result type from asyncio.gather for this task
                    err_msg = f"Unexpected result type from gather for tool '{tool_name}': {type(gather_result)}"
                    self.logger.error(err_msg)
                    tool_response = ToolResponse(
                        name=tool_name,
                        result=None,
                        error=err_msg,
                        error_type="InternalGatherResultError", # More specific error type
                        execution_id=current_execution_id, # May or may not be available
                        llm_tool_call_id=llm_tool_call_id,
                        conversation_id=self.conversation_id,
                    )
                
                processed_responses.append(tool_response)

            except Exception as processing_e: # Error during the processing of a single result
                self.logger.error(
                    f"Error processing result for tool '{tool_name}' (LLM ID: {llm_tool_call_id}): {processing_e}",
                    exc_info=True,
                )
                # Ensure an error response is added if one wasn't already from the gather_result
                if not any(r.llm_tool_call_id == llm_tool_call_id for r in processed_responses):
                    processed_responses.append(
                        ToolResponse(
                            name=tool_name,
                            result=None,
                            error=f"Result processing error: {processing_e}",
                            error_type="ResultProcessingLoopError",
                            execution_id=current_execution_id, # May or may not be available
                            llm_tool_call_id=llm_tool_call_id,
                            conversation_id=self.conversation_id,
                        )
                    )
        
        self.logger.debug(f"Processed {len(processed_responses)} non-streaming results. Overall success in gather: {any_tool_succeeded_in_gather}.")
        return processed_responses, any_tool_succeeded_in_gather

    async def execute_tools_non_streaming(
        self,
        tool_calls: list["ChatCompletionMessageToolCall"],
        parent_run_execution_id: str | None = None,
    ) -> tuple[list[ToolResponse], bool]:
        """
        Orchestrates the validation, execution, and result processing for
        multiple non-streaming tool calls.

        It prepares tasks using `_prepare_non_streaming_tasks`, awaits their
        completion, and then processes the results using 
        `_process_gathered_non_streaming_results`.

        Args:
            tool_calls: List of tool calls from the LLM.
            parent_run_execution_id: The execution ID of the parent run.

        Returns:
            A tuple containing:
                - A list of processed ToolResponse objects.
                - A boolean indicating if at least one tool execution was successful.
        """
        self.logger.debug(
            f"ToolExecutor: Executing {len(tool_calls)} tool(s) non-streaming."
        )
        if not tool_calls:
            return [], False

        all_tool_responses: list[ToolResponse] = []
        
        llm_tool_call_details: dict[str, "ChatCompletionMessageToolCall"] = {
            tc.id: tc for tc in tool_calls
        }

        # --- Task Preparation Phase (delegated) ---
        initial_error_responses, tasks_to_await = await self._prepare_non_streaming_tasks(
            tool_calls, parent_run_execution_id
        )
        all_tool_responses.extend(initial_error_responses)

        if not tasks_to_await:
            self.logger.warning(
                "No valid non-streaming tool tasks created for execution.",
                extra={"initial_call_count": len(tool_calls)},
            )
            # Determine overall_success: if any of initial_error_responses were actually successes (should not happen with this structure)
            # For now, assuming if tasks_to_await is empty, overall_success is false unless an initial_error_response was a success.
            # This part might need a slight tweak depending on what _prepare_non_streaming_tasks can return in initial_error_responses.
            # If it strictly returns errors, then success is False.
            return all_tool_responses, False 

        self.logger.debug(f"Awaiting {len(tasks_to_await)} non-streaming tool task(s).")
        
        # --- Task Execution & Gathering Phase ---
        task_llm_ids = list(tasks_to_await.keys())
        gathered_task_results = await asyncio.gather(
            *tasks_to_await.values(), return_exceptions=True
        )
        self.logger.debug("Gather complete for non-streaming tasks.")

        # --- Result Processing Phase (delegated) ---
        processed_responses_from_gather, any_tool_succeeded_in_gather = self._process_gathered_non_streaming_results(
            gathered_task_results, task_llm_ids, llm_tool_call_details
        )
        all_tool_responses.extend(processed_responses_from_gather)
        
        overall_success = any_tool_succeeded_in_gather

        self.logger.info(
            f"ToolExecutor: Non-streaming execution finished for {len(tool_calls)} request(s). Overall success: {overall_success}"
        )
        return all_tool_responses, overall_success

    async def execute_tools_streaming(
        self,
        tool_calls: dict[str, dict[str, str]],
        chunk_queue: Queue,
        parent_run_execution_id: str,
    ) -> list[asyncio.Task]:
        """
        Validates arguments and launches execution tasks concurrently.
        Returns the list of created tasks immediately.
        Puts validation/creation error chunks directly onto the queue.
        """
        self.logger.debug(
            f"ToolExecutor: Launching {len(tool_calls)} tool task(s) for streaming."
        )
        if not tool_calls:
            return []

        tasks: list[asyncio.Task] = []
        for llm_tool_call_id, tool_info in tool_calls.items():
            tool_name = tool_info.get("name")
            args_str = tool_info.get("args_str", "{}")

            if not tool_name:
                # Create the specific error object to pass to the handler
                error_to_handle = ToolNotFoundError(message="Tool name missing in request.", tool_name="unknown_tool")
                await self._handle_tool_launch_error(
                    chunk_queue=chunk_queue,
                    llm_tool_call_id=llm_tool_call_id,
                    tool_name=None, # tool_name is indeed None here
                    error_obj=error_to_handle,
                    parent_run_execution_id=parent_run_execution_id,
                    error_origin=ErrorOrigin.TOOL_TASK_INSTANTIATION_ERROR
                )
                continue

            # Validate arguments before creating the task
            validated_args, validation_error = self._validate_tool_arguments(
                tool_name=tool_name,
                llm_tool_call_id=llm_tool_call_id,
                args_str=args_str,
            )

            if validation_error: # validation_error is already a ToolError instance
                await self._handle_tool_launch_error(
                    chunk_queue=chunk_queue,
                    llm_tool_call_id=llm_tool_call_id,
                    tool_name=tool_name,
                    error_obj=validation_error, # Pass the error object directly
                    parent_run_execution_id=parent_run_execution_id,
                    error_origin=ErrorOrigin.TOOL_TASK_INSTANTIATION_ERROR
                )
                continue
            
            # Safety check: _validate_tool_arguments should return an error if validated_args is None
            if validated_args is None: 
                internal_error = ToolValidationError(
                    message=f"Internal validation error: Validated args are None but no validation error was returned for tool '{tool_name}'.",
                    tool_name=tool_name
                )
                await self._handle_tool_launch_error(
                    chunk_queue=chunk_queue,
                    llm_tool_call_id=llm_tool_call_id,
                    tool_name=tool_name,
                    error_obj=internal_error,
                    parent_run_execution_id=parent_run_execution_id,
                    error_origin=ErrorOrigin.TOOL_TASK_INSTANTIATION_ERROR
                )
                continue

            # If validation succeeded, create the task
            try:
                task = asyncio.create_task(
                    self._execute_single_tool_streaming(
                        llm_tool_call_id=llm_tool_call_id,
                        tool_name=tool_name,
                        validated_args=validated_args,
                        chunk_queue=chunk_queue,
                        parent_run_execution_id=parent_run_execution_id,
                    ),
                    name=f"streaming_tool_{llm_tool_call_id}",
                )
                tasks.append(task) 
                self.logger.debug(
                    f"Launched streaming task for '{tool_name}' (LLM ID: {llm_tool_call_id})"
                )
            except Exception as creation_error: # Catch synchronous errors during asyncio.create_task
                await self._handle_tool_launch_error(
                    chunk_queue=chunk_queue,
                    llm_tool_call_id=llm_tool_call_id,
                    tool_name=tool_name,
                    error_obj=creation_error, # Pass the actual exception
                    parent_run_execution_id=parent_run_execution_id,
                    error_origin=ErrorOrigin.TOOL_TASK_INSTANTIATION_ERROR
                )
                # Do not add to tasks list

        self.logger.info(f"ToolExecutor: Launched {len(tasks)} streaming tool task(s).")
        return tasks

    async def _process_async_generator_tool_result(
        self,
        tool_call_result_generator: AsyncGenerator,
        chunk_queue: Queue,
        llm_tool_call_id: str,
        tool_name: str,
        execution_id: str | None, # From agent.call_tool
        parent_run_execution_id: str,
        callable_type: str | None # From agent.call_tool
    ):
        """
        Processes a tool result that is an AsyncGenerator (typically a streaming sub-agent).

        Uses SubAgentStreamProcessor to adapt the generator's output into standard chunks
        and queues a final TOOL_END or ERROR chunk.
        """
        self.logger.debug(
            f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}, ExecID: {execution_id}) returned stream. Processing...",
            extra={"llm_tool_call_id": llm_tool_call_id, "tool_name": tool_name},
        )
        processor = SubAgentStreamProcessor(
            parent_llm_tool_call_id=llm_tool_call_id,
            sub_agent_execution_id=execution_id,
            sub_agent_name=tool_name,
            master_agent_name=self.agent.name,
            master_agent_execution_id=parent_run_execution_id,
            agent_call_tracker=self.agent.call_tracker,
            context_creator=self._create_execution_context,
            queue=chunk_queue, # SubAgentStreamProcessor puts intermediate chunks here
        )
        # Process the stream and get the final status
        final_status: SubAgentFinalStatus = await processor.process_stream(
            gen=tool_call_result_generator
        )
        self.logger.debug(
            f"SubAgentStreamProcessor finished for tool '{tool_name}' (LLM ID: {llm_tool_call_id}). Status: {final_status.success}",
            extra={"llm_tool_call_id": llm_tool_call_id, "tool_name": tool_name},
        )

        # --- Create Final Chunk based on Status ---
        final_context_type = ChunkType.TOOL_END if final_status.success else ChunkType.ERROR
        final_context = self._create_execution_context(
            parent_execution_id=parent_run_execution_id,
            chunk_type=final_context_type,
            callable_type=callable_type or CallableType.UNKNOWN,
            tool_name=tool_name,
            llm_tool_call_id=llm_tool_call_id,
            execution_id=execution_id,
            sub_agent_name=tool_name, # Relevant for sub-agent context
            sub_agent_execution_id=execution_id, # Relevant for sub-agent context
        )

        final_chunk: dict[str, Any]
        if final_status.success:
            final_content_obj = {
                "status": "success", 
                "type": "sub_agent_stream_completed",
                "sub_agent_output": ""  # Empty since it was already forwarded chunk by chunk
            }
            content_str = serialize_tool_result(final_content_obj, tool_name)
            final_chunk = {
                "type": ChunkType.TOOL_END,
                "role": MessageRole.TOOL,
                "tool_call_id": llm_tool_call_id,
                "name": tool_name,
                "content": content_str,
                "execution_context": final_context,
            }
            self.logger.debug(
                f"Creating tool_end chunk for parent call {llm_tool_call_id} based on sub-agent success."
            )
        else:
            error_msg = final_status.error_message or "Sub-agent failed with unknown error."
            error_type = final_status.error_type or "SUBAGENT_FAILURE"
            self.logger.warning(
                f"Creating error chunk for parent call {llm_tool_call_id} based on sub-agent failure: {error_msg} (Type: {error_type})"
            )
            final_chunk = create_error_chunk(
                tool_call_id=llm_tool_call_id,
                error_message=error_msg,
                name=tool_name,
                execution_context=final_context,
            )
            final_chunk["error"]["type"] = error_type
        
        await self._safe_put_queue(chunk_queue, final_chunk)


    async def _execute_single_tool_streaming(
        self,
        llm_tool_call_id: str,
        tool_name: str,
        validated_args: dict[str, Any],
        chunk_queue: Queue,
        parent_run_execution_id: str,
    ):
        """
        Helper coroutine that executes a single tool/sub-agent for streaming mode.
        Assumes arguments have already been parsed and validated by the caller.
        (Docstring remains largely the same, or slightly updated for brevity)
        """
        execution_id: str | None = None
        callable_type: str | None = None
        tool_icon: str | None = None 

        self.logger.debug(
            f"Executing validated streaming tool: Name='{tool_name}', LLM ID={llm_tool_call_id}"
        )

        try:
            # --- Get Tool Instance to access metadata ---
            tool_instance: BaseTool | None = self.agent.tool_manager.get_tool(tool_name)
            if not tool_instance: # Check for tool existence FIRST
                 self.logger.error(f"Tool '{tool_name}' instance not found during execution planning!")
                 # This specific error will be caught by the broader try-except and handled by _handle_streaming_execution_error
                 raise ToolNotFoundError(message=f"Tool '{tool_name}' not found during execution.", tool_name=tool_name)
            
            tool_icon = tool_instance.icon # Now safe to access icon

            # 1. Call Agent's Tool Method
            tool_call_result, execution_id, callable_type = await self.agent.call_tool(
                tool_name=tool_name,
                validated_args=validated_args,
                tool_call_id=llm_tool_call_id,
                parent_execution_id=parent_run_execution_id,
                conversation_id=self.conversation_id,
                stream=True,
            )

            # 2. Put 'tool_start' Chunk (including icon)
            start_chunk_context = self._create_execution_context(
                parent_execution_id=parent_run_execution_id,
                chunk_type=ChunkType.TOOL_START,
                callable_type=callable_type or CallableType.UNKNOWN,
                tool_name=tool_name,
                llm_tool_call_id=llm_tool_call_id,
                execution_id=execution_id,
            )
            start_chunk = {
                "type": ChunkType.TOOL_START,
                "role": MessageRole.TOOL,
                "tool_call_id": llm_tool_call_id,
                "name": tool_name,
                "arguments": validated_args,
                "content": None,
                "icon": tool_icon,
                "execution_context": start_chunk_context,
            }
            await self._safe_put_queue(chunk_queue, start_chunk)

            # 3. Process Result (Generator or Direct Response)
            if isinstance(tool_call_result, AsyncGenerator):
                await self._process_async_generator_tool_result(
                    tool_call_result_generator=tool_call_result,
                    chunk_queue=chunk_queue,
                    llm_tool_call_id=llm_tool_call_id,
                    tool_name=tool_name,
                    execution_id=execution_id,
                    parent_run_execution_id=parent_run_execution_id,
                    callable_type=callable_type
                )
            elif isinstance(tool_call_result, ToolResponse):
                # --- Handle Direct ToolResponse (Remains Inline) ---
                self.logger.debug(
                    f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}, ExecID: {execution_id}) returned direct ToolResponse.",
                    extra={"llm_tool_call_id": llm_tool_call_id, "tool_name": tool_name},
                )
                end_chunk_context = self._create_execution_context(
                    parent_execution_id=parent_run_execution_id,
                    chunk_type=(
                        ChunkType.TOOL_END
                        if not tool_call_result.error
                        else ChunkType.ERROR
                    ),
                    callable_type=callable_type or CallableType.UNKNOWN,
                    tool_name=tool_name,
                    llm_tool_call_id=llm_tool_call_id,
                    execution_id=execution_id,
                )
                if tool_call_result.error:
                    self.logger.warning(
                        f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}, ExecID: {execution_id}) returned error directly: {tool_call_result.error}",
                        extra={"llm_tool_call_id": llm_tool_call_id,"tool_name": tool_name,},
                    )
                    error_chunk = create_error_chunk(
                        tool_call_id=llm_tool_call_id,
                        error_message=tool_call_result.error,
                        name=tool_name,
                        execution_context=end_chunk_context,
                    )
                    error_chunk["error"]["type"] = (
                        tool_call_result.error_type or "ToolExecutionError"
                    ) 
                    if (hasattr(tool_call_result, "details") and tool_call_result.details): 
                        error_chunk["error"]["details"] = tool_call_result.details
                    await self._safe_put_queue(chunk_queue, error_chunk)
                else:
                    result_content_str = serialize_tool_result(
                        tool_call_result, tool_name 
                    )
                    result_chunk = {
                        "type": ChunkType.TOOL_END,
                        "role": MessageRole.TOOL,
                        "tool_call_id": llm_tool_call_id,
                        "name": tool_name,
                        "content": result_content_str,
                        "execution_context": end_chunk_context,
                    }
                    await self._safe_put_queue(chunk_queue, result_chunk)
            else:
                # agent.call_tool returned an unexpected type
                err_msg = f"Unexpected result type from agent.call_tool for '{tool_name}': {type(tool_call_result)}"
                self.logger.error(
                    err_msg,
                    extra={"llm_tool_call_id": llm_tool_call_id, "tool_name": tool_name,},
                )
                raise ToolExecutionError(
                    message=err_msg,
                    tool_name=tool_name,
                    details={"returned_type": type(tool_call_result).__name__},
                )

        except (ToolError, FrameworkError) as fe:
            await self._handle_streaming_execution_error(
                fe, chunk_queue, llm_tool_call_id, tool_name, execution_id,
                parent_run_execution_id, callable_type, ErrorOrigin.TOOL_EXECUTOR_STREAMING
            )
            raise ToolExecutionError( # Re-raise for the task to be seen as failed
                message=f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}) failed during streaming.",
                tool_name=tool_name,
            ) from fe
        except Exception as e:
            await self._handle_streaming_execution_error(
                e, chunk_queue, llm_tool_call_id, tool_name, execution_id,
                parent_run_execution_id, callable_type, ErrorOrigin.TOOL_EXECUTOR_STREAMING_UNEXPECTED
            )
            raise ToolExecutionError( # Re-raise for the task to be seen as failed
                message=f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}) failed unexpectedly during streaming.",
                tool_name=tool_name,
            ) from e
        finally:
            self.logger.debug(f"Executing finally block for tool '{tool_name}' (LLM ID: {llm_tool_call_id}). Putting sentinel.")
            await self._safe_put_queue(chunk_queue, None)

    async def _safe_put_queue(self, queue: Queue, item: dict | None):
        """Safely put item onto the queue, handling potential QueueFull."""
        try:
            await queue.put(item)
        except asyncio.QueueFull:
            self.logger.error(
                f"Chunk queue full! Failed to put item: {str(item)[:100]}..."
            )
        except Exception as e:
            self.logger.error(f"Failed to put item on queue: {e}", exc_info=True)

    async def _handle_tool_launch_error(
        self,
        chunk_queue: Queue,
        llm_tool_call_id: str,
        tool_name: str | None,
        error_obj: Exception, 
        parent_run_execution_id: str,
        error_origin: ErrorOrigin
    ):
        """
        Handles errors that occur before a tool task is created (e.g., validation).

        Logs the error, creates a standardized error chunk, and puts it onto the
        provided chunk_queue along with a sentinel.

        Args:
            chunk_queue: The queue to put the error chunk and sentinel onto.
            llm_tool_call_id: The ID of the tool call from the LLM.
            tool_name: The name of the tool, if known.
            error_obj: The exception object that was raised.
            parent_run_execution_id: The execution ID of the parent agent run.
            error_origin: The origin of the error (e.g., argument validation).
        """
        actual_tool_name = tool_name or "unknown_tool"
        error_message = getattr(error_obj, 'message', str(error_obj))

        self.logger.error(
            f"Failed to launch/validate tool '{actual_tool_name}': {error_message}",
            extra={
                "llm_tool_call_id": llm_tool_call_id,
                "tool_name": actual_tool_name,
                "parent_run_execution_id": parent_run_execution_id,
                "error_origin": error_origin.value if isinstance(error_origin, Enum) else str(error_origin),
            }
        )

        # Constructing the execution_context for create_error_chunk
        error_chunk_exec_context = self._create_execution_context(
            parent_execution_id=parent_run_execution_id,
            chunk_type=ChunkType.ERROR,
            llm_tool_call_id=llm_tool_call_id,
            tool_name=actual_tool_name,
            error_origin=error_origin,
        )

        error_chunk_dict = create_error_chunk(
            error_message=getattr(error_obj, 'message', str(error_obj)),
            error_type=type(error_obj).__name__,
            tool_call_id=llm_tool_call_id,
            name=actual_tool_name,
            details=getattr(error_obj, 'details', None),
            execution_context=error_chunk_exec_context
        )
        
        await self._safe_put_queue(chunk_queue, error_chunk_dict)
        await self._safe_put_queue(chunk_queue, None) 

    async def _handle_streaming_execution_error(
        self,
        e: Exception, 
        chunk_queue: Queue,
        llm_tool_call_id: str,
        tool_name: str,
        execution_id: str | None, 
        parent_run_execution_id: str,
        callable_type: str | None, 
        error_origin: ErrorOrigin
    ):
        """
        Handles errors that occur during the streaming execution of a tool.

        Logs the error and creates a standardized error chunk, putting it onto the
        provided chunk_queue. It does not put a sentinel; the caller's finally
        block is responsible for that.

        Args:
            e: The exception object.
            chunk_queue: The queue to put the error chunk onto.
            llm_tool_call_id: The ID of the tool call from the LLM.
            tool_name: The name of the tool.
            execution_id: The execution ID of this specific tool invocation, if available.
            parent_run_execution_id: The execution ID of the parent agent run.
            callable_type: The type of the callable (e.g., 'tool', 'sub_agent').
            error_origin: The specific origin of the error during streaming.
        """
        self.logger.error(
            f"Error during streaming execution of tool '{tool_name}' (LLM ID: {llm_tool_call_id}): {e}",
            exc_info=True, 
            extra={
                "llm_tool_call_id": llm_tool_call_id, 
                "tool_name": tool_name,
                "execution_id": execution_id
            },
        )
        
        error_message = getattr(e, 'message', str(e))
        error_type_str = type(e).__name__
        error_details = None
        actual_tool_name_for_chunk = tool_name 

        if isinstance(e, FrameworkError): 
            error_message = e.message or error_message 
            error_details = getattr(e, 'details', None)
            if isinstance(e, ToolError):
                actual_tool_name_for_chunk = e.tool_name or tool_name 

        error_chunk_context = self._create_execution_context(
            parent_execution_id=parent_run_execution_id,
            chunk_type=ChunkType.ERROR,
            callable_type=callable_type or CallableType.UNKNOWN,
            tool_name=actual_tool_name_for_chunk, 
            llm_tool_call_id=llm_tool_call_id,
            execution_id=execution_id,
            error_origin=error_origin,
        )

        error_chunk_dict = create_error_chunk(
            tool_call_id=llm_tool_call_id,
            error_message=error_message,
            name=actual_tool_name_for_chunk,
            execution_context=error_chunk_context
        )
        if "error" not in error_chunk_dict:
             error_chunk_dict["error"] = {"message": error_message}
        error_chunk_dict["error"]["type"] = error_type_str
        if error_details:
            error_chunk_dict["error"]["details"] = error_details
        
        await self._safe_put_queue(chunk_queue, error_chunk_dict)
