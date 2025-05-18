"""
This module defines the BaseAgent class, the foundational building block for
all autonomous agents within the framework. It orchestrates core agent behaviors,
including:

1.  Initialization: Sets up agent properties, including name, LLM service,
    tool manager, call tracker, system prompts, and LLM configurations.
2.  Tool Management: Delegates tool registration and listing to an injected
    ToolManager instance. Provides a robust `call_tool` method for executing
    tools (including sub-agents) with argument validation, retry logic (based on
    tool-specific configuration), and comprehensive call tracking.
3.  Agent Interaction: Facilitates calling other registered agents via `call_agent`,
    ensuring interactions are tracked.
4.  Planner-Solver Execution Model: Implements an optional two-phase execution
    flow (`_run_with_planner`) if an agent is decorated with `@planner`:
    a.  Planning Phase: Invokes a specialized LLM call (the "planner") to analyze
        the user's request and conversation history. The planner determines if
        tool use is necessary and, if so, generates a structured plan (JSON output).
        If no plan/tool use is needed, it indicates this to bypass plan execution.
    b.  Solver Phase: If a plan is generated, the BaseAgent (the "solver") uses
        this plan to augment its system prompt, guiding its subsequent LLM calls
        and tool executions to fulfill the user's request. If no plan was needed,
        the agent proceeds with a standard execution turn.
5.  Standard Execution: If no planner is configured, or if the planner determines
    no plan is needed for a given turn, the agent executes a standard
    conversation turn using the ConversationManager.
6.  Conversation Management: Delegates the turn-by-turn conversation flow
    (LLM calls, tool execution, history updates) to the `Conversation` class,
    configuring it appropriately based on whether a planner-generated plan is active.
7.  History Management for Planner/Solver: Ensures that conversation history
    is correctly passed and utilized by both the planner and the solver,
    filtering out system messages where appropriate to allow dynamic system
    prompt injection (e.g., inserting the current plan).

The BaseAgent is designed to be subclassed for specific agent implementations
(e.g., MasterAgent, specialized sub-agents) and configured using decorators
like `@agent` and `@planner` for defining their unique behaviors and properties.
"""

import asyncio
import json
import uuid
import re
from collections.abc import AsyncGenerator
from collections.abc import (
    AsyncGenerator as AsyncGeneratorABC,
)
from typing import Any, TypedDict, Optional, Dict
import inspect

from prompts import get_system_prompt, format_tools_section, get_tool_names_string
from tenacity import (
    RetryError,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    wait_fixed,
)

# Use direct import from the top-level package ('agent-server')
from error_handling import ToolExecutionError, ToolNotFoundError, ToolRetryFailedError
from .base_tool import BaseTool
from .call_tracker import CallTracker
from .conversation.conversation_manager import Conversation
from .base_tool import BaseTool

# Framework imports
from .enhanced_logger import LogEventType, get_logger
from .llm_service import LLMService
from .models import AgentResponse, ToolResponse, RetryStrategy, ChunkType, create_error_chunk, MessageRole, HistoryMessage
from .openai_utils import (
    convert_to_openai_messages,
)
from .registry import agent_registry
from .request_tracer import tracer
from .tool_manager import ToolManager

# Import specific retryable exceptions
from openai import APIConnectionError, APITimeoutError, RateLimitError
import httpx

# Get the enhanced logger
logger = get_logger()

# Constants
MAX_DEPTH = 10


# Define the structure for pending tool call data
class PendingToolCallData(TypedDict):
    name: str | None
    args_chunks: list[str]
    is_name_complete: bool


class BaseAgent:
    """
    Base class for modular agents, managing tools via ToolManager
    and handling execution logic. Dependencies like ToolManager and CallTracker
    are injected during initialization.
    """

    def __init__(
        self,
        name: str,
        llm_service: LLMService,
        tool_manager: ToolManager,
        call_tracker: CallTracker,
        system_prompt: str | None = None,
        llm_config: dict[str, Any] | None = None,
        examples: list[dict[str, Any]] | None = None,
        icon: str | None = None,
    ):
        """
        Initializes the BaseAgent with injected dependencies.

        Args:
            name: The name of the agent.
            llm_service: An instance conforming to the LLMService protocol.
            tool_manager: An instance of ToolManager specific to this agent.
            call_tracker: An instance of CallTracker (can be shared or per-agent).
            system_prompt: Optional system prompt string. If None, generated automatically.
            llm_config: Optional dictionary for LLM configuration (e.g., model, temperature).
            examples: Optional list of example interactions for prompt generation.
            icon: Optional string identifier for a UI icon associated with the agent.
        """
        self.name = name
        self.description = ""
        self.history = []
        self.stream_depth = 0
        self.icon = icon

        logger.info(
            f"Initializing agent: {name}", event=LogEventType.SYSTEM_INFO, agent=name
        )

        # --- LLM Service and Config ---
        if not isinstance(llm_service, LLMService):
            raise TypeError("llm_service must implement the LLMService protocol.")
        self.llm_service = llm_service

        default_llm_config = {"model": "gpt-4o-mini", "temperature": 0.7}
        self.llm_config = llm_config or default_llm_config
        if "model" not in self.llm_config:
            logger.warning(
                f"Agent '{self.name}' llm_config missing 'model'. Defaulting to gpt-4o-mini."
            )
            self.llm_config["model"] = "gpt-4o-mini"

        # --- Inject Dependencies ---
        if not isinstance(tool_manager, ToolManager):
            raise TypeError(
                f"tool_manager must be an instance of ToolManager, got {type(tool_manager)}"
            )
        self.tool_manager = tool_manager

        if not isinstance(call_tracker, CallTracker):
            raise TypeError(
                f"call_tracker must be an instance of CallTracker, got {type(call_tracker)}"
            )
        self.call_tracker = call_tracker

        # --- System Prompt ---
        self.system_prompt = system_prompt or get_system_prompt(
            agent_type=self.name, 
            examples=examples,
            tools_definitions=self.tool_manager.list_tools(format="openai")
        )

        # --- Other Initialization ---
        self._active_tool_call_tasks: dict[str, asyncio.Task] = {}

        logger.info(
            "Agent initialized with injected dependencies",
            event=LogEventType.SYSTEM_INFO,
            agent=self.name,
            data={
                "llm_config": self.llm_config,
                "system_prompt_length": (
                    len(self.system_prompt) if self.system_prompt else 0
                ),
                "examples_count": len(examples) if examples else 0,
                "tool_manager_id": id(self.tool_manager),
                "call_tracker_id": id(self.call_tracker),
            },
        )

    # --- Tool Management (Delegated) ---
    def register_tool(self, tool_instance: BaseTool):
        """Registers a tool by delegating to the ToolManager, adding uniqueness check."""
        if not isinstance(tool_instance, BaseTool):
             raise TypeError("Object to register must be an instance of BaseTool.")

        tool_name = tool_instance.name
        # *** Tool Uniqueness Check ***
        if self.tool_manager.get_tool(tool_name) is not None:
            # Raise ValueError if the tool name already exists for this agent
            raise ValueError(f"Duplicate tool name: Tool '{tool_name}' is already registered for agent '{self.name}'.")

        # If check passes, delegate to ToolManager's registration
        self.tool_manager.register_tool(tool_instance)

    def list_tools(self, format: str = "openai") -> list[Any]:
        """Lists available tools by delegating to the ToolManager."""
        return self.tool_manager.list_tools(format=format)

    async def call_tool(
        self,
        tool_name: str,
        validated_args: dict[str, Any],
        tool_call_id: str | None = None,  # ID assigned by OpenAI
        parent_execution_id: str | None = None,
        conversation_id: str | None = None,
        stream: bool = True,
    ) -> tuple[Any, str | None, str | None]:
        """
        Call a tool with validated arguments and handle retries and errors.

        Args:
            tool_name: Name of the tool to call
            validated_args: Pre-validated arguments dict
            tool_call_id: LLM's original call ID
            parent_execution_id: Calling context execution ID
            conversation_id: Current conversation ID
            stream: Whether to stream responses

        Returns:
            tuple: (tool_result, execution_id, callable_type)
                - tool_result: ToolResponse object or AsyncGenerator for subAgents
                - execution_id: CallTracker ID for this execution
                - callable_type: 'tool' or 'sub_agent'

        Raises:
            ToolNotFoundError: If tool doesn't exist
            ToolExecutionError: On execution failure
        """
        tool_instance = self.tool_manager.get_tool(tool_name)

        if not tool_instance:
            raise ToolNotFoundError(
                message=f"Tool '{tool_name}' is not registered with agent '{self.name}'.",
                tool_name=tool_name,
            )

        callable_type = tool_instance.callable_type
        is_sub_agent = callable_type == "sub_agent"

        # --- Prepare Retry Configuration ---
        retry_enabled = (
            tool_instance.retry_strategy
            and tool_instance.retry_strategy != RetryStrategy.NONE
        )
        max_attempts = (
            (tool_instance.max_retries or 0) + 1 if retry_enabled else 1
        )
        retry_kwargs = {"stop": stop_after_attempt(max_attempts)}
        if retry_enabled:
            # Define wait strategy
            if tool_instance.retry_strategy == RetryStrategy.EXPONENTIAL_BACKOFF:
                retry_kwargs["wait"] = wait_exponential(
                    multiplier=(tool_instance.backoff_factor or 1),
                    min=(tool_instance.retry_delay or 0.1), max=10,
                )
            else: # Simple or Conditional (use fixed delay for now)
                retry_kwargs["wait"] = wait_fixed(tool_instance.retry_delay or 0.5)
            # Define exceptions to retry on
            if tool_instance.retry_on_exceptions:
                retry_kwargs["retry"] = retry_if_exception_type(tuple(tool_instance.retry_on_exceptions))
            else: # Default transient errors
                default_retry_exceptions = (
                    APIConnectionError, APITimeoutError, RateLimitError,
                    httpx.TimeoutException, httpx.NetworkError,
                    asyncio.TimeoutError, IOError
                 )
                retry_kwargs["retry"] = retry_if_exception_type(default_retry_exceptions)
            logger.debug(f"Retry enabled for tool '{tool_name}': Strategy={tool_instance.retry_strategy}, MaxAttempts={max_attempts}")


        # --- Define the core execution logic (to be retried) ---
        async def attempt_tool_call():
            nonlocal conversation_id
            
            # Always start a call tracking entry, but store the original OpenAI ID
            call_id = self.call_tracker.start_call(
                call_type=callable_type,
                parent_execution_id=parent_execution_id,
                agent_name=self.name,
                tool_name=tool_name,
            )
            
            result = None
            error = None
            try:
                with logger.with_context(call_id=call_id, agent=self.name, tool=tool_name):
                    # --- Logging TOOL_START / AGENT_CALL_START ---
                    tracer.log(
                        (LogEventType.TOOL_START if callable_type == "tool" else LogEventType.AGENT_CALL_START),
                        {
                            "tool_name": tool_name, "arguments": validated_args, "is_sub_agent": is_sub_agent,
                            "attempt": attempt_tool_call.retry.statistics["attempt_number"] if retry_enabled else 1,
                        },
                        agent=self.name, tool=tool_name,
                    )

                    tool_kwargs = validated_args.copy()

                    # --- Inject LLM Service for specific tools that need it ---
                    # Check if the tool function signature expects 'llm_service'
                    # This requires inspecting the tool function signature.
                    tool_func_sig = inspect.signature(tool_instance.func)
                    if "llm_service" in tool_func_sig.parameters:
                         tool_kwargs["llm_service"] = self.llm_service
                         logger.debug(f"Injecting self.llm_service into call for tool '{tool_name}'")

                    if is_sub_agent:
                        # Sub-agent wrappers *do* expect stream and kwargs which contain context
                        tool_kwargs["stream"] = stream
                        # Pass necessary context *within* kwargs for sub-agent wrapper
                        if conversation_id is not None:
                           tool_kwargs["conversation_id"] = conversation_id # Re-add specifically for sub-agent wrapper
                        tool_kwargs["execution_id"] = call_id # Re-add specifically for sub-agent wrapper
                        logger.debug(f"Calling sub-agent wrapper '{tool_name}' with stream={stream}...")

                    # --- Execute Tool ---
                    # Now tool_kwargs only contains validated args for standard tools,
                    # but includes stream/conversation_id/execution_id for sub-agent wrappers
                    # And potentially includes 'llm_service' if the tool needs it
                    result = await tool_instance(**tool_kwargs) # <-- Call with potentially updated kwargs


                    # --- Logging TOOL_END / AGENT_CALL_END (Success) ---
                    log_event = (LogEventType.TOOL_END if callable_type == "tool" else LogEventType.AGENT_CALL_END)
                    log_data = {"tool_name": tool_name, "status": "success"}
                    if not (is_sub_agent and isinstance(result, AsyncGeneratorABC)):
                        res_str = str(result) if result is not None else "None"
                        log_data["result_preview"] = res_str[:100] + ("..." if len(res_str) > 100 else "")
                    tracer.log(log_event, log_data, agent=self.name, tool=tool_name)

                    # --- End Tracker Call (Success) ---
                    self.call_tracker.end_call(execution_id=call_id, result=result)
                    return result, call_id

            except Exception as e:
                error = e
                # --- Logging TOOL_ERROR / AGENT_ERROR ---
                logger.warning(
                    f"Attempt {attempt_tool_call.retry.statistics['attempt_number'] if retry_enabled else 1} for tool '{tool_name}' failed: {e}",
                    exc_info=False, # Keep exc_info=False unless needed for deep debug
                )
                log_event = (LogEventType.TOOL_ERROR if callable_type == "tool" else LogEventType.AGENT_ERROR)
                tracer.log(
                    log_event,
                    {
                        "tool_name": tool_name, "error": str(e), "error_type": type(e).__name__,
                        "attempt": attempt_tool_call.retry.statistics["attempt_number"] if retry_enabled else 1,
                    },
                    agent=self.name, tool=tool_name,
                )

                # --- End Tracker Call (Error) ---
                self.call_tracker.end_call(execution_id=call_id, error=error)
                raise e  # Re-raise exception for tenacity

        # --- Apply the retry decorator ---
        if retry_enabled:
            retry_decorator = retry(**retry_kwargs)
            decorated_attempt_call = retry_decorator(attempt_tool_call)
        else:
            decorated_attempt_call = attempt_tool_call

        # --- Execute the (potentially retried) call ---
        final_result = None
        execution_call_id = None # Holds ID of final attempt
        final_error = None

        try:
            # First try-except handles retry logic
            final_result, execution_call_id = await decorated_attempt_call()
            
            # Inner attempt_tool_call function has its own try-except for each individual attempt

            # --- Process Successful Result ---
            if is_sub_agent and isinstance(final_result, AsyncGeneratorABC):
                # Return the original OpenAI ID for external reference
                return final_result, execution_call_id, callable_type
            else:
                tool_response = ToolResponse(
                    name=tool_name,
                    result=final_result,
                    call_id=execution_call_id,  # Internal call tracking ID
                    llm_tool_call_id=tool_call_id,  # Original OpenAI ID
                    conversation_id=conversation_id,
                    error=None,
                    error_type=None,
                )
                # Return the execution_call_id for internal tracking
                # But frontend will use tool_call_id from the ToolResponse
                return tool_response, execution_call_id, callable_type

        except RetryError as e:
            final_error = e.last_attempt.exception() if e.last_attempt else ToolExecutionError(
                "RetryError with no last attempt info", tool_name=tool_name
            )
            logger.error(f"Tool call '{tool_name}' failed after all retry attempts: {final_error}")
            # --- FIX 3: Use correct parent ID for lookup ---
            last_attempt_execution_id = self.call_tracker.get_last_id_for_parent(
                parent_execution_id=parent_execution_id # Use the actual parent ID
                # Do NOT pass llm_tool_call_id here
            )
            if not last_attempt_execution_id:
                logger.error(f"Could not retrieve last execution ID for failed tool call '{tool_name}' (Parent: {parent_execution_id}). Error response will lack specific execution ID.")
                execution_call_id_for_response = None
            else:
                 execution_call_id_for_response = last_attempt_execution_id

            # --- Create ToolResponse for RetryError ---
            error_type_str = type(final_error).__name__
            error_message = str(final_error)
            if isinstance(final_error, ToolExecutionError) and not final_error.execution_id:
                 final_error.execution_id = execution_call_id_for_response
            tool_response = ToolResponse(
                name=tool_name, result=None, call_id=execution_call_id_for_response,
                llm_tool_call_id=tool_call_id, conversation_id=conversation_id,
                error=error_message, error_type=error_type_str,
            )
            # Note: call_tracker.end_call was already called inside the failed attempt's except block
            return tool_response, execution_call_id_for_response, callable_type

        except Exception as e:
             # --- Handle unexpected errors outside the retry loop ---
            logger.exception(f"Unexpected error during call_tool for '{tool_name}': {e}")
            last_exec_id = None
            # Try to find last attempt ID if retries were enabled
            if retry_enabled and parent_execution_id: # Check parent_execution_id exists
                 try:
                    last_exec_id = self.call_tracker.get_last_id_for_parent(
                        parent_execution_id=parent_execution_id
                    )
                 except Exception as lookup_err:
                     logger.error(f"Error looking up last execution ID during unexpected error handling: {lookup_err}")

            # --- Create ToolResponse for unexpected error ---
            error_response = ToolResponse(
                 name=tool_name, result=None, call_id=last_exec_id, # Use looked-up ID or None
                 llm_tool_call_id=tool_call_id, conversation_id=conversation_id,
                 error=str(e), error_type=type(e).__name__
            )
             # If an execution ID was found, ensure its call record is ended
            if last_exec_id:
                 # Check if it's still active before ending (might have ended in a failed attempt)
                 if self.call_tracker.get_call_by_id(last_exec_id): # Assumes get_call_by_id checks active_calls
                      logger.warning(f"Ending call record {last_exec_id} due to unexpected error outside retry loop.")
                      self.call_tracker.end_call(execution_id=last_exec_id, error=e)

            return error_response, last_exec_id, callable_type

    # --- Core Agent Logic ---

    async def call_agent(
        self,
        agent_name: str,
        message: str,
        history: list[dict] | None = None,
        stream: bool = True,
        parent_call_id: str | None = None,
        conversation_id: str | None = None,
    ) -> AgentResponse | AsyncGenerator[dict[str, Any], None]:
        """
        Call another agent and track the interaction.

        Args:
            agent_name: Name of the agent to call
            message: Message to send to the agent
            history: Optional conversation history
            stream: Whether to stream the response
            parent_call_id: ID of the parent call (if any)
            conversation_id: ID of the conversation (if any)

        Returns:
            The agent's response
        """
        agent = agent_registry.get(agent_name)
        if not agent:
            error_msg = f"Agent {agent_name} not found in registry"
            logger.error(
                error_msg,
                event=LogEventType.AGENT_ERROR,
                agent=self.name,
                data={"target_agent": agent_name},
            )
            raise ValueError(error_msg)

        # Start tracking the agent call
        call_id = self.call_tracker.start_call(
            call_type="agent",
            parent_execution_id=parent_call_id,
            agent_name=agent_name,  # This is the target agent
            message=message,
        )

        # Set context for logs related to *this specific call* to another agent
        with logger.with_context(
            call_id=call_id, agent=self.name
        ):  # Context agent is the *caller* (self.name)
            try:
                logger.info(
                    f"Calling agent '{agent_name}'",
                    event=LogEventType.AGENT_CALL_START,
                    data={
                        "target_agent": agent_name,
                        "message": message,
                    },
                )

                # Call the target agent's run method
                response = await agent.run(
                    message=message,
                    history=history,
                    stream=stream,
                    parent_call_id=call_id,
                    conversation_id=conversation_id,
                )

                # End tracking *this* agent call
                self.call_tracker.end_call(
                    execution_id=call_id, result=response  # Might be large or a generator
                )

                logger.info(
                    f"Agent call to '{agent_name}' completed",
                    event=LogEventType.AGENT_CALL_END,
                    data={
                        "target_agent": agent_name,
                    },
                )

                return response

            except Exception as e:
                # End tracking *this* agent call with error
                self.call_tracker.end_call(execution_id=call_id, error=str(e))

                logger.error(
                    f"Error calling agent {agent_name}: {str(e)}",
                    event=LogEventType.AGENT_ERROR,
                    data={
                        "target_agent": agent_name,
                        "error": str(e),
                    },
                    exc_info=True,
                )

                # Create an AgentResponse with error information (imported at top)
                error_response = AgentResponse(
                    content=f"Error calling agent {agent_name}: {str(e)}",
                    error=str(e),
                    error_type=type(e).__name__,
                    conversation_id=conversation_id,  # Pass back conversation_id
                )

                return error_response

    async def run(
        self,
        message: str,
        history: list[dict | HistoryMessage] | None = None, # Can be List[HistoryMessage] or List[Dict]
        stream: bool = True,
        parent_call_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
    ) -> AgentResponse | AsyncGenerator[dict[str, Any], None]:
        """
        Run the agent.
        If a planner is configured, it will use the planner-solver pattern.
        Otherwise, it delegates to the ConversationManager for standard execution.
        """
        current_message_id = message_id or str(uuid.uuid4())
        agent_run_call_id = self.call_tracker.start_call(
            call_type="agent_run",
            parent_execution_id=parent_call_id,
            agent_name=self.name,
            message=message, # Log the incoming message summary
        )

        with logger.with_context(
            conversation_id=conversation_id,
            message_id=current_message_id,
            call_id=agent_run_call_id, # This is the agent_run_call_id for the entire run
            agent=self.name,
        ):
            try:
                if hasattr(self, '_planner_config'):
                    # --- Execute with Planner ---
                    # The _run_with_planner method is responsible for its own
                    # history and message handling when interacting with the planner LLM
                    # and subsequently when calling ConversationManager for the solver phase.
                    response_gen_or_obj = self._run_with_planner(
                        original_message=message,
                        original_history=history, # Pass original history for planner
                        stream=stream,
                        conversation_id=conversation_id,
                        current_message_id=current_message_id,
                        agent_run_call_id=agent_run_call_id
                    )
                    if stream:
                        async def stream_wrapper():
                            try:
                                # _run_with_planner returns an async generator directly
                                generator = response_gen_or_obj
                                async for chunk in generator:
                                    yield chunk
                                self.call_tracker.end_call(execution_id=agent_run_call_id, result={"status": "stream_completed"})
                            except Exception as e_wrapper:
                                self.call_tracker.end_call(execution_id=agent_run_call_id, error=str(e_wrapper))
                                raise
                        return stream_wrapper()
                    else: # Non-streaming planner path
                        final_response_data = None
                        # _run_with_planner returns an async generator.
                        # For non-streaming, this generator yields a single dict: {"final_response_object": AgentResponse}
                        async for single_yielded_item in response_gen_or_obj:
                            if isinstance(single_yielded_item, dict) and "final_response_object" in single_yielded_item:
                                final_response_data = single_yielded_item["final_response_object"]
                            else:
                                # Log an error if the yielded item is not the expected dict
                                logger.error(
                                    f"Planner non-streaming path from _run_with_planner yielded unexpected item type: {type(single_yielded_item)}. Item: {str(single_yielded_item)[:200]}",
                                    extra={"agent_run_call_id": agent_run_call_id}
                                )
                            break # We only expect one item from the generator in non-streaming mode

                        if not isinstance(final_response_data, AgentResponse):
                            logger.error(
                                f"Planner non-streaming path did not result in a final AgentResponse. Got: {type(final_response_data)}",
                                extra={"agent_run_call_id": agent_run_call_id}
                            )
                            final_response_data = AgentResponse(
                                content="Error: Planner failed to produce a valid response.",
                                error="PlannerInternalError",
                                error_type="InternalError",
                                conversation_id=conversation_id,
                                message_id=current_message_id
                            )
                        self.call_tracker.end_call(execution_id=agent_run_call_id, result=final_response_data)
                        logger.info(f"Agent run (with planner) completion (non-streaming), agent_run_call_id: {agent_run_call_id}")
                        return final_response_data

                else:
                    # --- Execute without Planner ---
                    prior_history_for_llm = []
                    if history:
                        for item_from_history in history:
                            # Determine role and content first, as they are always needed.
                            # Handle both Pydantic models and dicts gracefully.
                            if hasattr(item_from_history, 'model_dump'):
                                item_dict = item_from_history.model_dump(mode='json', exclude_none=True) 
                            elif isinstance(item_from_history, dict):
                                item_dict = item_from_history
                            else:
                                logger.warning(f"Skipping unexpected history item type: {type(item_from_history)}")
                                continue

                            role = item_dict.get("role")
                            content = item_dict.get("content", "")

                            if not role:
                                logger.warning(f"History item missing 'role': {item_dict}")
                                continue
                            
                            llm_message: Dict[str, Any] = {"role": role, "content": content} # Send role as string

                            # Add fields specific to certain roles, as per OpenAI spec
                            if role == MessageRole.ASSISTANT:
                                if "tool_calls" in item_dict and item_dict["tool_calls"]:
                                    llm_message["tool_calls"] = item_dict["tool_calls"]
                                if llm_message["content"] is None and llm_message.get("tool_calls"):
                                    llm_message["content"] = ""

                            elif role == MessageRole.TOOL:
                                if "tool_call_id" in item_dict:
                                    llm_message["tool_call_id"] = item_dict["tool_call_id"]
                                else:
                                    logger.warning(f"Tool message missing 'tool_call_id': {item_dict}")
                            
                            prior_history_for_llm.append(llm_message)
                    
                    # Now prior_history_for_llm contains only the fields needed by the LLM

                    convo_manager = Conversation( 
                        agent_name=self.name,
                        agent_id=agent_run_call_id, 
                        llm_service=self.llm_service,
                        tool_manager=self.tool_manager,
                        system_prompt=self.system_prompt, # BaseAgent provides its specific system_prompt
                        llm_config=self.llm_config,      
                        tool_executor=self.call_tool
                    )

                    # ConversationManager.run will handle its system prompt and add the current 'message'.
                    if stream:
                        response_gen = await convo_manager.run(
                            message=message, 
                            history=prior_history_for_llm, 
                            conversation_id=conversation_id,
                            message_id=current_message_id,
                            stream=True
                        )
                        return response_gen
                    else:
                        agent_response: AgentResponse = await convo_manager.run(
                            message=message, 
                            history=prior_history_for_llm,
                            conversation_id=conversation_id,
                            message_id=current_message_id,
                            stream=False
                        )
                        self.call_tracker.end_call(execution_id=agent_run_call_id, result=agent_response)
                        logger.info(f"Agent run completed (non-streaming, no planner). Agent: {self.name}, Run ID: {agent_run_call_id}")
                        return agent_response

            except Exception as e:
                self.call_tracker.end_call(execution_id=agent_run_call_id, error=str(e))
                logger.error(f"Error in agent run ({self.name}): {str(e)}", exc_info=True)
                return AgentResponse( # Ensure a consistent error response structure
                    content=f"An error occurred during agent processing: {str(e)}",
                    message_id=current_message_id,
                    conversation_id=conversation_id,
                    error=str(e),
                    error_type=type(e).__name__
                )

    async def _run_with_planner(
        self,
        original_message: str,
        original_history: list[dict] | None,
        stream: bool,
        conversation_id: str,
        current_message_id: str,
        agent_run_call_id: str,
    ):
        """
        Execute agent with the planner-solver pattern.

        This method:
        1. Runs a planning phase to determine if tools are needed
        2. If plan is needed, runs solver phase with the plan
        3. If no plan is needed, runs standard execution

        Args:
            original_message: User's message
            original_history: Conversation history
            stream: Whether to stream responses
            conversation_id: Current conversation ID
            current_message_id: Message identifier
            agent_run_call_id: Parent execution ID

        Returns:
            AsyncGenerator yielding response chunks
        """
        planner_config = self._planner_config
        parsed_planner_output: Dict = None
        planner_text_output_for_solver: str = ""
        
        # --- 1. Planning Phase ---
        planner_call_id = self.call_tracker.start_call(
            call_type="planner_phase",
            parent_execution_id=agent_run_call_id,
            agent_name=self.name,
            message=original_message
        )

        try:
            with logger.with_context(call_id=planner_call_id):
                logger.info(f"Starting planner phase for agent '{self.name}'")
                tools_for_planner_openai = self.tool_manager.list_tools(format="openai")
                tools_str = format_tools_section(tools_for_planner_openai, detailed=True) 
                tool_names_str = get_tool_names_string(tools_for_planner_openai)

                planner_sys_prompt_template = planner_config.get("planner_system_prompt")
                planner_user_prompt_str = planner_config.get("planner_user_prompt")
                current_planner_llm_config = planner_config.get("planner_llm_config")

                if not all([planner_sys_prompt_template, planner_user_prompt_str, current_planner_llm_config]):
                    logger.error("Planner configuration is missing required keys.")
                    if stream:
                        yield create_error_chunk(
                            error_message="Planner configuration incomplete.",
                            conversation_id=conversation_id, message_id=current_message_id,
                            error_type="PlannerConfigError"
                        )
                    raise ValueError("Planner configuration incomplete.")

                planner_system_prompt = planner_sys_prompt_template.format(
                    tools_string=tools_str,
                    tool_names_string=tool_names_str
                )
                planner_user_content = planner_user_prompt_str.format(task=original_message)

                planner_history_raw = convert_to_openai_messages(original_history) if original_history else []
                planner_history_no_system = [msg for msg in planner_history_raw if msg.get("role") != "system"]

                planner_llm_messages = planner_history_no_system 
                planner_llm_messages.insert(0, {"role": "system", "content": planner_system_prompt})
                planner_llm_messages.append({"role": "user", "content": planner_user_content})

                accumulated_json_str = ""
                if stream:
                    yield {"type": ChunkType.PLANNER_START, "conversation_id": conversation_id, "message_id": current_message_id}
                    async for chunk in self.llm_service.create_stream(
                        messages=planner_llm_messages,
                        model=current_planner_llm_config.get("model"),
                        temperature=current_planner_llm_config.get("temperature"),
                        response_format={"type": "json_object"}
                    ):
                        if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                            accumulated_json_str += chunk.choices[0].delta.content
                else:
                    completion = await self.llm_service.create_completion(
                        messages=planner_llm_messages,
                        model=current_planner_llm_config.get("model"),
                        temperature=current_planner_llm_config.get("temperature"),
                        response_format={"type": "json_object"}
                    )
                    if completion.choices and completion.choices[0].message and completion.choices[0].message.content:
                        accumulated_json_str = completion.choices[0].message.content

                # Inner try for JSON parsing
                try:
                    cleaned_json_str = accumulated_json_str.strip()
                    if cleaned_json_str.startswith("```json"):
                        cleaned_json_str = cleaned_json_str[7:]
                    if cleaned_json_str.endswith("```"):
                        cleaned_json_str = cleaned_json_str[:-3]
                    cleaned_json_str = cleaned_json_str.strip()

                    data = json.loads(cleaned_json_str)
                    parsed_planner_output = data

                    if not isinstance(parsed_planner_output, dict) or "plan_needed" not in parsed_planner_output:
                        raise ValueError("Parsed JSON does not conform to expected planner output structure.")

                    logger.info(f"Planner JSON output: {parsed_planner_output}")
                    if parsed_planner_output.get("plan_needed") and parsed_planner_output.get("plan_steps"):
                        planner_text_output_for_solver = "\n".join(f"- {step}" for step in parsed_planner_output["plan_steps"])
                    
                    if stream: # Send PLANNER_END once parsing is successful
                        yield {
                            "type": ChunkType.PLANNER_END, 
                            "plan_needed": parsed_planner_output.get("plan_needed", False),
                            "plan_steps": parsed_planner_output.get("plan_steps", []),
                            "reasoning": parsed_planner_output.get("reasoning", ""),
                            "conversation_id": conversation_id, "message_id": current_message_id
                        }

                except (json.JSONDecodeError, ValueError, TypeError) as e_parse:
                    logger.error(f"Planner output was not valid JSON or did not match schema: {e_parse}. Raw: '{accumulated_json_str}'")
                    parsed_planner_output = {"plan_needed": False, "reasoning": f"Error parsing planner JSON output: {e_parse}"}
                    if stream:
                        yield {"type": ChunkType.PLANNER_ERROR, "error": str(e_parse), "raw_output": accumulated_json_str, "conversation_id": conversation_id, "message_id": current_message_id}
                        yield { # Still send a PLANNER_END to signify this phase is done
                            "type": ChunkType.PLANNER_END, 
                            "plan_needed": False, "reasoning": "Failed to parse planner JSON.", "plan_steps": [],
                            "conversation_id": conversation_id, "message_id": current_message_id
                        }
            
            self.call_tracker.end_call(execution_id=planner_call_id, result=parsed_planner_output)

        except Exception as e_planner:
            logger.error(f"Critical error in planner phase execution: {e_planner}", exc_info=True)
            # Ensure parsed_planner_output is robustly set for the decision logic later
            parsed_planner_output = {"plan_needed": False, "reasoning": f"Critical planner error: {e_planner}", "plan_steps": []}
            
            self.call_tracker.end_call(execution_id=planner_call_id, error=str(e_planner), result_summary=parsed_planner_output)
            
            if stream:
                yield {"type": ChunkType.PLANNER_ERROR, "error": str(e_planner), "conversation_id": conversation_id, "message_id": current_message_id}
                yield {
                    "type": ChunkType.PLANNER_END, 
                    "plan_needed": False, "reasoning": f"Critical planner error: {e_planner}", "plan_steps": [],
                    "conversation_id": conversation_id, "message_id": current_message_id
                }
        
        # DECISION POINT: Based on planner output, choose execution path
        if not parsed_planner_output or not parsed_planner_output.get("plan_needed"):
            logger.info(f"DECISION: No plan needed. Reason: {parsed_planner_output.get('reasoning', 'N/A') if parsed_planner_output else 'N/A'}")
            
            history_for_standard_run = convert_to_openai_messages(original_history) if original_history else []
            logger.info(f"DECISION: Prepared history_for_standard_run. Length: {len(history_for_standard_run)}")
            
            standard_convo_manager = Conversation(
                agent_name=self.name, agent_id=agent_run_call_id, 
                llm_service=self.llm_service, tool_manager=self.tool_manager,
                system_prompt=self.system_prompt, llm_config=self.llm_config,
                tool_executor=self.call_tool
            )
            logger.info(f"DECISION: Initialized standard_convo_manager for agent '{self.name}'. About to call .run() (no plan needed).")
            if stream:
                async for chunk in await standard_convo_manager.run(
                    message=original_message, history=history_for_standard_run, 
                    conversation_id=conversation_id, message_id=current_message_id, stream=True
                ):
                    logger.debug(f"DECISION (No Plan Path): Yielding chunk from standard_convo_manager: {chunk.get('type')}")
                    yield chunk
            else:
                final_response_obj: AgentResponse = await standard_convo_manager.run(
                    message=original_message, history=history_for_standard_run,
                    conversation_id=conversation_id, message_id=current_message_id, stream=False
                )
                yield {"final_response_object": final_response_obj}
                return

        else: # A plan is needed
            logger.info(f"DECISION: Planner provided a plan for agent '{self.name}'. Proceeding with solver phase. Reasoning: {parsed_planner_output.get('reasoning')}")
            # --- 2. Execution Phase (Main Agent using the textual plan) ---
            main_agent_execution_call_id = self.call_tracker.start_call(
                call_type="solver_phase", 
                parent_execution_id=agent_run_call_id, 
                agent_name=self.name,
                message=f"Task: {original_message} (with guidance from planner)"
            )
            logger.debug(f"Plan steps for solver: {planner_text_output_for_solver}")

            try:
                with logger.with_context(call_id=main_agent_execution_call_id):
                    # ... (original_system_prompt, plan_guidance_intro, augmented_system_prompt setup) ...
                    original_system_prompt = self.system_prompt
                    plan_guidance_intro = f"\n\n---\nGuidance from Specialized Planning Unit (Reasoning: {parsed_planner_output.get('reasoning', 'N/A')}):\nThe following plan is suggested:\n\n"
                    augmented_system_prompt = original_system_prompt + plan_guidance_intro + planner_text_output_for_solver + "\n---"
                    
                    # ... (history_for_main_agent_no_system setup) ...
                    history_for_main_agent_raw = convert_to_openai_messages(original_history) if original_history else []
                    history_for_main_agent_no_system = [
                        msg for msg in history_for_main_agent_raw if msg.get("role") != "system"
                    ]

                    main_convo_manager = Conversation(
                        agent_name=self.name, agent_id=main_agent_execution_call_id,
                        llm_service=self.llm_service, tool_manager=self.tool_manager,
                        system_prompt=augmented_system_prompt, llm_config=self.llm_config,
                        tool_executor=self.call_tool
                    )
                    logger.info(f"DECISION: Initialized main_convo_manager for agent '{self.name}' (plan provided). About to call .run().")


                    if stream:
                        async for chunk in await main_convo_manager.run(
                            message=original_message, history=history_for_main_agent_no_system,
                            conversation_id=conversation_id, message_id=current_message_id, stream=True
                        ):
                            logger.debug(f"DECISION (Plan Path): Yielding chunk from main_convo_manager: {chunk.get('type')}")
                            yield chunk
                        self.call_tracker.end_call(execution_id=main_agent_execution_call_id, result={"status": "main_agent_stream_completed_with_plan"})
                    else:
                        final_response_obj: AgentResponse = await main_convo_manager.run(
                            message=original_message, history=history_for_main_agent_no_system,
                            conversation_id=conversation_id, message_id=current_message_id, stream=False
                        )
                        self.call_tracker.end_call(execution_id=main_agent_execution_call_id, result=final_response_obj)
                        yield {"final_response_object": final_response_obj}
                        return

            except Exception as e_main_agent_exec:
                logger.error(f"Critical error in main agent execution (with plan): {e_main_agent_exec}", exc_info=True)
                if 'main_agent_execution_call_id' in locals() and self.call_tracker.get_call_by_id(main_agent_execution_call_id):
                     self.call_tracker.end_call(execution_id=main_agent_execution_call_id, error=str(e_main_agent_exec))

                if stream:
                    yield create_error_chunk(
                        error_message=f"Main agent execution error: {str(e_main_agent_exec)}",
                        conversation_id=conversation_id, message_id=current_message_id,
                        error_type=type(e_main_agent_exec).__name__
                    )
                    yield {"type": ChunkType.STREAM_END, "role": "assistant", "conversation_id": conversation_id, "message_id": current_message_id}
                else: 
                     error_agent_response = AgentResponse(
                        content=f"Error during main agent execution: {str(e_main_agent_exec)}",
                        error=str(e_main_agent_exec), error_type=type(e_main_agent_exec).__name__,
                        conversation_id=conversation_id, message_id=current_message_id
                    )
                     yield {"final_response_object": error_agent_response}
                     return

    # --- Tool Cancellation ---
    async def cancel_tool_call_task(self, tool_call_id: str) -> bool:
        """Attempt to cancel an ongoing tool call task initiated by this agent.
        NOTE: This implementation uses `_active_tool_call_tasks`.
              The population of `_active_tool_call_tasks` needs to be verified
              against current tool execution mechanisms (e.g., ToolExecutor)
              as this cancellation logic might be outdated or for a specific direct invocation pattern.
        """
        task = self._active_tool_call_tasks.pop(tool_call_id, None)
        if task and not task.done():
            try:
                task.cancel()
                await task  # Allow cancellation to propagate
                logger.info(f"Agent '{self.name}' cancelled tool call {tool_call_id}")
                return True
            except asyncio.CancelledError:
                logger.info(
                    f"Tool call {tool_call_id} cancellation confirmed for agent '{self.name}'."
                )
                return True
            except Exception as e:
                logger.error(
                    f"Error during cancellation of tool call {tool_call_id} for agent '{self.name}': {e}"
                )
                return False
        elif task:
            logger.warning(
                f"Agent '{self.name}' attempted to cancel tool call {tool_call_id} which was already done."
            )
            return False
        else:
            logger.warning(
                f"Agent '{self.name}' attempted to cancel unknown or already completed tool call ID: {tool_call_id}"
            )
            return False
