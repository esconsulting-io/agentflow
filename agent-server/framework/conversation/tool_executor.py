import asyncio
import json
from collections.abc import AsyncGenerator
from asyncio import Queue, TaskGroup
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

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
    from ..base_tool import BaseTool  # Import BaseTool for type hint

logger = get_logger()


class ToolExecutor:
    """
    Handles the execution of tools and sub-agents requested by the LLM.

    Manages argument validation via Pydantic, concurrent execution,
    error handling, and interaction with stream processors for sub-agents.
    Uses asyncio.TaskGroup for managing streaming tasks.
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
            agent: The BaseAgent instance that owns the tools to be executed.
            conversation_id: The ID of the current conversation.
            context_creator: A callable (_create_execution_context) for chunk context.
        """
        if not agent:
            raise ValueError("Agent instance is required.")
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

        Args:
            tool_name: The name of the tool.
            llm_tool_call_id: The original tool_call_id from the LLM request.
            args_str: The JSON string of arguments from the LLM.

        Returns:
            Tuple containing:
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

    async def execute_tools_non_streaming(
        self,
        tool_calls: list["ChatCompletionMessageToolCall"],
        parent_run_execution_id: str | None = None,
    ) -> tuple[list[ToolResponse], bool]:
        """
        Validates arguments and executes multiple tools concurrently for non-streaming mode.
        Includes argument validation before task creation.
        """
        self.logger.debug(
            f"ToolExecutor: Executing {len(tool_calls)} tool(s) non-streaming."
        )
        if not tool_calls:
            return [], False

        tasks = {}
        results: list[ToolResponse] = []
        any_tool_succeeded = False
        llm_tool_call_details: dict[str, ChatCompletionMessageToolCall] = {
            tc.id: tc for tc in tool_calls
        }

        # --- Task Creation Phase (with Pre-validation) ---
        for tool_call in tool_calls:
            tool_name = tool_call.function.name
            llm_tool_call_id = tool_call.id
            args_str = tool_call.function.arguments

            # Validate arguments first
            validated_args, validation_error = self._validate_tool_arguments(
                tool_name=tool_name,
                llm_tool_call_id=llm_tool_call_id,
                args_str=args_str,
            )

            if validation_error:
                # If validation failed, convert the ToolError to a ToolResponse and skip task creation
                self.logger.warning(
                    f"Validation failed for non-streaming tool '{tool_name}' (LLM ID: {llm_tool_call_id}): {validation_error}"
                )
                results.append(
                    ToolResponse(
                        name=tool_name,
                        result=None,
                        execution_id=None,
                        llm_tool_call_id=llm_tool_call_id,
                        error=validation_error.message,
                        # Use precise error type from the exception class name
                        error_type=type(validation_error).__name__,
                        conversation_id=self.conversation_id,
                        details=validation_error.details,  # Include details if present
                    )
                )
                continue

            if validated_args is None:
                # Should not happen if validation didn't produce an error, but safety check
                err_msg = f"Internal validation error: Validated args are None but no error for tool '{tool_name}'."
                self.logger.error(
                    err_msg,
                    extra={
                        "tool_name": tool_name,
                        "llm_tool_call_id": llm_tool_call_id,
                    },
                )
                results.append(
                    ToolResponse(
                        name=tool_name,
                        result=None,
                        execution_id=None,
                        llm_tool_call_id=llm_tool_call_id,
                        error=err_msg,
                        error_type="InternalValidationError",  # Use a distinct type
                        conversation_id=self.conversation_id,
                    )
                )
                continue

            # If validation successful, create the task with validated args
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
                tasks[llm_tool_call_id] = task
                self.logger.debug(
                    f"Created non-streaming task for '{tool_name}' (LLM ID: {llm_tool_call_id})"
                )

            except Exception as e:
                # Catch unexpected errors during task creation itself (after validation)
                err_msg = (
                    f"Failed to create task for tool '{tool_name}' post-validation: {e}"
                )
                self.logger.error(
                    err_msg,
                    exc_info=True,
                    extra={
                        "tool_name": tool_name,
                        "llm_tool_call_id": llm_tool_call_id,
                    },
                )
                # Use a more specific error type if possible, otherwise keep generic
                error_type = (
                    type(e).__name__
                    if not isinstance(e, FrameworkError)
                    else type(e).__name__
                )
                results.append(
                    ToolResponse(
                        name=tool_name,
                        result=None,
                        execution_id=None,
                        llm_tool_call_id=llm_tool_call_id,
                        error=err_msg,
                        error_type=error_type,  # "TASK_CREATION_ERROR"
                        conversation_id=self.conversation_id,
                    )
                )

        # --- Task Execution & Gathering Phase ---
        if not tasks:
            self.logger.warning(
                "No valid tool tasks created for execution.",
                extra={"initial_call_count": len(tool_calls)},
            )
            return results, False  # Return accumulated validation/creation errors

        self.logger.debug(f"Awaiting {len(tasks)} non-streaming tool task(s).")
        gather_results = await asyncio.gather(*tasks.values(), return_exceptions=True)
        self.logger.debug("Gather complete for non-streaming tasks.")

        # --- Result Processing Phase ---
        for llm_tool_call_id, gather_result in zip(
            tasks.keys(), gather_results, strict=False
        ):
            tool_name = llm_tool_call_details[llm_tool_call_id].function.name
            tool_response: ToolResponse | None = None
            execution_id: str | None = None

            try:
                if isinstance(gather_result, Exception):
                    # Handle exceptions raised by agent.call_tool or within the tool itself
                    self.logger.error(
                        f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}) execution failed: {gather_result}",
                        exc_info=isinstance(gather_result, Exception),
                    )
                    error_message = str(gather_result)
                    error_type = type(gather_result).__name__
                    error_details = None

                    # If it's our specific ToolError or FrameworkError, use its details
                    if isinstance(gather_result, ToolError):
                        error_type = type(
                            gather_result
                        ).__name__  # Use specific class name
                        error_message = gather_result.message or error_message
                        error_details = gather_result.details
                        # We might have execution_id even on error if CallTracker ran
                        # TODO: Enhance agent.call_tool to return execution_id even if it raises ToolError
                    elif isinstance(gather_result, FrameworkError):
                        error_type = type(gather_result).__name__
                        error_message = gather_result.message or error_message
                        error_details = gather_result.details

                    tool_response = ToolResponse(
                        name=tool_name,
                        error=error_message,
                        error_type=error_type,
                        execution_id=execution_id,
                        llm_tool_call_id=llm_tool_call_id,
                        conversation_id=self.conversation_id,
                        details=error_details,
                    )
                elif isinstance(gather_result, tuple) and len(gather_result) >= 1:
                    # Expecting (result_object, execution_id, callable_type) from agent.call_tool
                    result_object = gather_result[0]
                    execution_id = gather_result[1] if len(gather_result) > 1 else None

                    if isinstance(result_object, ToolResponse):
                        tool_response = result_object
                        tool_response.execution_id = execution_id
                        tool_response.llm_tool_call_id = llm_tool_call_id
                    else:
                        # This indicates an issue within agent.call_tool's return format
                        err_msg = f"Unexpected result type from non-streaming tool call '{tool_name}': {type(result_object)}"
                        self.logger.error(err_msg)
                        tool_response = ToolResponse(
                            name=tool_name,
                            error=err_msg,
                            error_type="InternalToolReturnError",
                            execution_id=execution_id,
                            llm_tool_call_id=llm_tool_call_id,
                            conversation_id=self.conversation_id,
                        )
                else:
                    # This indicates an issue with asyncio.gather or task structure
                    err_msg = f"Unexpected result type from gather for tool '{tool_name}': {type(gather_result)}"
                    self.logger.error(err_msg)
                    tool_response = ToolResponse(
                        name=tool_name,
                        error=err_msg,
                        error_type="InternalGatherError",
                        execution_id=execution_id,
                        llm_tool_call_id=llm_tool_call_id,
                        conversation_id=self.conversation_id,
                    )

                results.append(tool_response)

                if tool_response and not tool_response.error:
                    any_tool_succeeded = True
                    self.logger.debug(
                        f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}, ExecID: {execution_id}) completed successfully."
                    )
                elif tool_response:
                    self.logger.warning(
                        f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}, ExecID: {execution_id}) failed: Type={tool_response.error_type}, Error={tool_response.error}"
                    )

            except Exception as processing_e:
                # Error during the processing loop itself
                self.logger.error(
                    f"Error processing result for tool '{tool_name}' (LLM ID: {llm_tool_call_id}): {processing_e}",
                    exc_info=True,
                )
                if not any(
                    r.llm_tool_call_id == llm_tool_call_id for r in results
                ):  # Avoid duplicate errors for same call_id
                    results.append(
                        ToolResponse(
                            name=tool_name,
                            error=f"Result processing error: {processing_e}",
                            error_type="ResultProcessingError",
                            execution_id=execution_id,
                            llm_tool_call_id=llm_tool_call_id,
                            conversation_id=self.conversation_id,
                        )
                    )

        self.logger.info(
            f"ToolExecutor: Non-streaming execution finished for {len(tool_calls)} request(s). Overall success: {any_tool_succeeded}"
        )
        return results, any_tool_succeeded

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
                self.logger.error(
                    f"Tool name missing for streaming exec (LLM ID: {llm_tool_call_id}). Skipping.",
                    extra={"llm_tool_call_id": llm_tool_call_id},
                )
                # Create error chunk using ToolNotFoundError details
                missing_name_error = ToolNotFoundError(
                    message="Tool name missing in request.",
                    tool_name="unknown_tool",
                )
                error_chunk = create_error_chunk(
                    tool_call_id=llm_tool_call_id,
                    error_message=missing_name_error.message,
                    name="unknown_tool",
                    execution_context=self._create_execution_context(
                        parent_execution_id=parent_run_execution_id,
                        chunk_type=ChunkType.ERROR,
                        llm_tool_call_id=llm_tool_call_id,
                        tool_name="unknown_tool",
                        error_origin=ErrorOrigin.TASK_CREATION_MISSING_NAME,
                    ),
                )
                # Set error type from the exception class name
                error_chunk["error"]["type"] = type(missing_name_error).__name__
                await self._safe_put_queue(chunk_queue, error_chunk)
                await self._safe_put_queue(chunk_queue, None)  # Ensure sentinel
                continue

            # Validate arguments before creating the task
            validated_args, validation_error = self._validate_tool_arguments(
                tool_name=tool_name,
                llm_tool_call_id=llm_tool_call_id,
                args_str=args_str,
            )

            if validation_error or validated_args is None:
                # Put error chunk + sentinel on queue
                await self._safe_put_queue(chunk_queue, error_chunk)
                await self._safe_put_queue(chunk_queue, None) # Put sentinel for this failed task
                continue # Skip task creation for this tool call

            # If validation succeeded, create the task WITHOUT TaskGroup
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
                tasks.append(task) # Add successfully created task to the list
                self.logger.debug(
                    f"Launched streaming task for '{tool_name}' (LLM ID: {llm_tool_call_id})"
                )
            except Exception as creation_error:
                # Handle synchronous errors during asyncio.create_task call itself
                self.logger.error(
                    f"Failed to create streaming task for '{tool_name}': {creation_error}",
                    exc_info=True,
                )
                # Put error chunk + sentinel on queue
                error_chunk = create_error_chunk(
                    tool_call_id=llm_tool_call_id,
                    error_message=f"Task creation failed: {creation_error}",
                    name=tool_name,
                    execution_context=self._create_execution_context(
                        parent_execution_id=parent_run_execution_id,
                        chunk_type=ChunkType.ERROR,
                        llm_tool_call_id=llm_tool_call_id,
                        tool_name=tool_name,
                        error_origin=ErrorOrigin.TASK_CREATION_TG,
                    ),
                )
                error_chunk["error"]["type"] = type(creation_error).__name__
                await self._safe_put_queue(chunk_queue, error_chunk)
                await self._safe_put_queue(chunk_queue, None)
                # Do not add to tasks list

        self.logger.info(f"ToolExecutor: Launched {len(tasks)} tool task(s).")
        return tasks # Return the list of launched tasks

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

        Args:
            llm_tool_call_id: The original tool_call_id from the LLM request.
            tool_name: The name of the tool to execute.
            validated_args: The dictionary of arguments already validated against the tool's schema.
            chunk_queue: The queue to put execution status chunks onto.
            parent_run_execution_id: Execution ID of the agent run calling this tool.

        Raises:
            ToolExecutionError: If execution fails (wrapping original), to be caught by the managing TaskGroup.
            Exception: Propagates other unexpected exceptions.
        """
        execution_id: str | None = None
        callable_type: str | None = None
        start_chunk_sent = False # Track if start chunk was successfully sent
        tool_icon: str | None = None # Variable to store icon

        self.logger.debug(
            f"Executing validated streaming tool: Name='{tool_name}', LLM ID={llm_tool_call_id}"
        )

        try:
            # --- Get Tool Instance to access metadata ---
            tool_instance: BaseTool | None = self.agent.tool_manager.get_tool(tool_name)
            if tool_instance:
                tool_icon = tool_instance.icon # Get the icon identifier
            else:
                # This case should ideally be caught by validation earlier,
                # but handle defensively just in case.
                 self.logger.error(f"Tool '{tool_name}' instance not found during execution!")
                 # Raise error or proceed without icon? Raising is safer.
                 raise ToolNotFoundError(message=f"Tool '{tool_name}' not found during execution.", tool_name=tool_name)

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
            start_chunk_sent = True

            # 3. Process Result (Generator or Direct Response)
            if isinstance(tool_call_result, AsyncGenerator):
                # --- Handle Streaming Sub-Agent ---
                self.logger.debug(
                    f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}, ExecID: {execution_id}) returned stream. Processing...",
                    extra={
                        "llm_tool_call_id": llm_tool_call_id,
                        "tool_name": tool_name,
                    },
                )
                processor = SubAgentStreamProcessor(
                    parent_llm_tool_call_id=llm_tool_call_id,
                    sub_agent_execution_id=execution_id,
                    sub_agent_name=tool_name,
                    master_agent_name=self.agent.name,
                    master_agent_execution_id=parent_run_execution_id,
                    agent_call_tracker=self.agent.call_tracker,
                    context_creator=self._create_execution_context,
                    queue=chunk_queue,
                )
                # Process the stream and get the final status
                final_status: SubAgentFinalStatus = await processor.process_stream(
                    gen=tool_call_result
                )
                self.logger.debug(
                    f"SubAgentStreamProcessor finished for tool '{tool_name}' (LLM ID: {llm_tool_call_id}). Status: {final_status.success}",
                    extra={
                        "llm_tool_call_id": llm_tool_call_id,
                        "tool_name": tool_name,
                    },
                )

                # --- Create Final Chunk based on Status ---
                final_chunk = None
                final_context = self._create_execution_context(
                    parent_execution_id=parent_run_execution_id,
                    chunk_type=(
                        ChunkType.TOOL_END if final_status.success else ChunkType.ERROR
                    ),
                    callable_type=callable_type or CallableType.UNKNOWN,
                    tool_name=tool_name,
                    llm_tool_call_id=llm_tool_call_id,
                    execution_id=execution_id,
                    sub_agent_name=tool_name,
                    sub_agent_execution_id=execution_id,
                )

                if final_status.success:
                    # Sub-agent succeeded, create tool_end for parent
                    final_content_obj = {
                        "result": final_status.aggregated_content,
                        "status": "sub_agent_completed",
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
                    # Sub-agent failed (either iteration or internal error)
                    error_msg = (
                        final_status.error_message
                        or "Sub-agent failed with unknown error."
                    )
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

                # Put the final chunk and the sentinel
                await self._safe_put_queue(chunk_queue, final_chunk)

            elif isinstance(tool_call_result, ToolResponse):
                # --- Handle Direct ToolResponse ---
                self.logger.debug(
                    f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}, ExecID: {execution_id}) returned direct ToolResponse.",
                    extra={
                        "llm_tool_call_id": llm_tool_call_id,
                        "tool_name": tool_name,
                    },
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
                        extra={
                            "llm_tool_call_id": llm_tool_call_id,
                            "tool_name": tool_name,
                        },
                    )
                    error_chunk = create_error_chunk(
                        tool_call_id=llm_tool_call_id,
                        error_message=tool_call_result.error,
                        name=tool_name,
                        execution_context=end_chunk_context,
                    )
                    # Use error type from the ToolResponse
                    error_chunk["error"]["type"] = (
                        tool_call_result.error_type or "ToolExecutionError"
                    )  # Default if missing
                    error_chunk["execution_context"] = end_chunk_context
                    # Include details if present in the ToolResponse
                    if (
                        hasattr(tool_call_result, "details")
                        and tool_call_result.details
                    ):  # Check if details exist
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
                    extra={
                        "llm_tool_call_id": llm_tool_call_id,
                        "tool_name": tool_name,
                    },
                )
                # Raise a specific ToolExecutionError indicating internal inconsistency
                raise ToolExecutionError(
                    message=err_msg,
                    tool_name=tool_name,
                    details={"returned_type": type(tool_call_result).__name__},
                )

        except (ToolError, FrameworkError) as fe:
            # Catch specific framework/tool errors raised by agent.call_tool or this function
            self.logger.error(
                f"Framework/Tool error during streaming execution of '{tool_name}' (LLM ID: {llm_tool_call_id}): {fe}",
                exc_info=True,
                extra={"llm_tool_call_id": llm_tool_call_id, "tool_name": tool_name},
            )
            error_message = fe.message
            # Use the specific exception class name as the type
            error_type = type(fe).__name__
            error_details = fe.details if hasattr(fe, "details") else None
            tool_name_from_exception = (
                fe.tool_name if isinstance(fe, ToolError) else tool_name
            )  # Prefer exception's name

            error_chunk = create_error_chunk(
                tool_call_id=llm_tool_call_id,
                error_message=error_message,
                name=tool_name_from_exception,
            )
            error_chunk["error"]["type"] = error_type
            if error_details:
                error_chunk["error"][
                    "details"
                ] = error_details  # Add details if available
            error_chunk["execution_context"] = self._create_execution_context(
                parent_execution_id=parent_run_execution_id,
                chunk_type=ChunkType.ERROR,
                callable_type=callable_type or CallableType.UNKNOWN,
                tool_name=tool_name,
                llm_tool_call_id=llm_tool_call_id,
                execution_id=execution_id,
                error_origin=ErrorOrigin.TOOL_EXECUTOR_STREAMING,
            )
            # Ensure error and sentinel are always sent on failure in this block.
            await self._safe_put_queue(chunk_queue, error_chunk)

            # Re-raise as ToolExecutionError to be caught by TaskGroup, preserving original cause
            raise ToolExecutionError(
                message=f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}) failed during streaming.",
                tool_name=tool_name,
            ) from fe

        except Exception as e:
            # Catch any other unexpected exception
            self.logger.error(
                f"Unexpected error during streaming execution of '{tool_name}' (LLM ID: {llm_tool_call_id}): {e}",
                exc_info=True,
                extra={"llm_tool_call_id": llm_tool_call_id, "tool_name": tool_name},
            )
            error_message = f"Unexpected execution failed: {e}"
            error_type = type(e).__name__

            error_chunk = create_error_chunk(
                tool_call_id=llm_tool_call_id,
                error_message=error_message,
                name=tool_name,
            )
            error_chunk["error"]["type"] = error_type
            error_chunk["execution_context"] = self._create_execution_context(
                parent_execution_id=parent_run_execution_id,
                chunk_type=ChunkType.ERROR,
                callable_type=callable_type or CallableType.UNKNOWN,
                tool_name=tool_name,
                llm_tool_call_id=llm_tool_call_id,
                execution_id=execution_id,
                error_origin=ErrorOrigin.TOOL_EXECUTOR_STREAMING_UNEXPECTED,
            )
            await self._safe_put_queue(chunk_queue, error_chunk)

            # Re-raise as ToolExecutionError, preserving original cause
            raise ToolExecutionError(
                message=f"Tool '{tool_name}' (LLM ID: {llm_tool_call_id}) failed unexpectedly during streaming.",
                tool_name=tool_name,
            ) from e

        finally:
            # Send sentinel value to signal completion (success or failure)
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
