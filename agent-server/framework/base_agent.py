"""
This module defines the BaseAgent class, the foundational building block for
all autonomous agents within the framework. It orchestrates core agent behaviors,
including:

1.  Initialization: Sets up agent properties, including name, LLM services (for
    main execution, reasoning, and self-reflection), tool manager, call tracker,
    system prompts, and various LLM configurations. Configuration precedence is
    typically: direct __init__ arguments > @agent decorator settings > internal defaults.

2.  Reasoning Phase (Optional): Before the main execution turn, if enabled, the
    agent can perform a preliminary reasoning step. This involves an LLM call
    (using a configurable reasoning prompt and LLM) to generate thoughts or a
    high-level plan. The output of this phase is injected into the conversation
    history as an assistant message (often using <thinking> tags) to guide the
    main LLM.

3.  Conversation Management & Main Execution: Delegates the primary turn-by-turn
    conversation flow (main LLM calls, tool execution requests, history updates)
    to the `Conversation` class. It passes the (potentially augmented by reasoning)
    history and the current user message to this manager.

4.  Self-Reflection/Verification Phase (Optional): After the `ConversationManager`
    generates a response, if enabled, the agent can perform a self-reflection
    step. This involves another LLM call (the "verification LLM" using a specific
    critique prompt) to assess the correctness and adequacy of the generated
    response against the original query and conversation history. The outcome can
    be used to annotate or (in future iterations) refine the response.

5.  Tool Management: Delegates tool registration and listing to an injected
    `ToolManager` instance. Provides a robust `call_tool` method for executing
    tools (including sub-agents) using pre-validated arguments, with retry logic
    (based on tool-specific configuration), and comprehensive call tracking.

6.  Agent Interaction: Facilitates calling other registered agents via `call_agent`,
    ensuring interactions are tracked.

The BaseAgent is designed to be subclassed for specific agent implementations
(e.g., MasterAgent, specialized sub-agents) and configured using decorators
like `@agent` and `@tool` for defining their unique behaviors, tools, and
operational parameters like reasoning and self-reflection.
"""

import asyncio
import json
import uuid
import re
from collections.abc import AsyncGenerator
from typing import Any, TypedDict, Optional, Dict, List, Union
import inspect
from enum import Enum

from prompts import get_system_prompt, format_tools_section, get_tool_names_string, DEFAULT_NATIVE_REASONING_PROMPT_TEMPLATE, DEFAULT_SELF_REFLECTION_PROMPT_TEMPLATE


# Use direct import from the top-level package ('agent-server')
from error_handling import ToolExecutionError, ToolNotFoundError, ToolRetryFailedError
from .base_tool import BaseTool
from .call_tracker import CallTracker
from .conversation.conversation_manager import Conversation
# from .base_tool import BaseTool

# Framework imports
from .enhanced_logger import LogEventType, get_logger
from .llm_service import LLMService, OpenAICompletionService
from .models import AgentResponse, ToolResponse, RetryStrategy, ChunkType, create_error_chunk, MessageRole, HistoryMessage, ReflectionResponse, DetailedReflectionFeedback
from .openai_utils import (
    convert_to_openai_messages,
)
from .registry import agent_registry
from .request_tracer import tracer
from .tool_manager import ToolManager
from .retry_manager import RetryManager

# Import specific retryable exceptions
from openai import APIConnectionError, APITimeoutError, RateLimitError
import httpx

from core.config import DEFAULT_AGENT_LLM_CONFIG, DEFAULT_REFLECTION_LLM_CONFIG, DEFAULT_BASE_SYSTEM_PROMPT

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
        system_prompt: Optional[str] = None,       # For FULL override via __init__
        llm_config: Optional[Dict[str, Any]] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
        icon: Optional[str] = None,
        enable_reasoning: bool = False,
        reasoning_llm_config: Optional[Dict[str, Any]] = None,
        reasoning_prompt_template: Optional[str] = None,
        reasoning_max_thought_steps: int = 3,
        custom_instructions: Optional[str] = None, # NEW __init__ param
        additional_context_for_prompt: Optional[Dict[str, Any]] = None, # NEW __init__ param
        enable_self_reflection: bool = False,
        reflection_llm_config: Optional[Dict[str, Any]] = None,
        reflection_prompt_template: Optional[str] = None,
        **kwargs # Catches description etc.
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
        agent_class_config = getattr(self.__class__, '_agent_config', {})

        # Name: Direct __init__ arg (required) > decorator
        self.name = name 
        if not self.name and agent_class_config.get('name'): # Should not happen if name is required for __init__
             self.name = agent_class_config.get('name')
        if not self.name:
            raise ValueError("Agent name must be provided either to __init__ or via @agent decorator.")


        # Standard attributes: __init__ arg > decorator > hardcoded default in __init__
        self.description = kwargs.get('description', agent_class_config.get('description', ""))
        self.history = kwargs.get('history', []) # history usually managed by run, not __init__
        self.stream_depth = kwargs.get('stream_depth', 0)
        self.icon = icon if icon is not None else agent_class_config.get('icon')
        
        # Examples: __init__ arg > decorator
        # Note: examples passed to __init__ take full precedence here
        _init_examples = examples
        _decor_examples = agent_class_config.get('examples')
        effective_examples = _init_examples if _init_examples is not None else _decor_examples

        logger.info(
            f"Initializing agent: {self.name}", event=LogEventType.SYSTEM_INFO, agent=self.name
        )

        # --- LLM Service and Config ---
        if not isinstance(llm_service, LLMService):
            raise TypeError("llm_service must implement the LLMService protocol.")
        self.llm_service = llm_service

        if not isinstance(tool_manager, ToolManager):
            raise TypeError(f"tool_manager must be an instance of ToolManager, got {type(tool_manager)}")
        self.tool_manager = tool_manager

        if not isinstance(call_tracker, CallTracker):
            raise TypeError(f"call_tracker must be an instance of CallTracker, got {type(call_tracker)}")
        self.call_tracker = call_tracker

        # LLM Config: __init__ arg > decorator > DEFAULT_AGENT_LLM_CONFIG
        _init_llm_config = llm_config
        _decor_llm_config = agent_class_config.get('llm_config')
        if _init_llm_config is not None:
            self.llm_config = _init_llm_config
        elif _decor_llm_config is not None:
            self.llm_config = _decor_llm_config
        else:
            self.llm_config = DEFAULT_AGENT_LLM_CONFIG.copy()

        if "model" not in self.llm_config:
            logger.warning(f"Agent '{self.name}' llm_config missing 'model'. Defaulting to gpt-4o-mini.")
            self.llm_config["model"] = "gpt-4o-mini"


        # System Prompt: __init__ arg > decorator > generated default
        _init_full_system_prompt = system_prompt
        _decor_full_system_prompt = agent_class_config.get('system_prompt')

        _init_custom_instructions = custom_instructions
        _decor_custom_instructions = agent_class_config.get('custom_instructions')
        final_custom_instructions = _init_custom_instructions if _init_custom_instructions is not None else _decor_custom_instructions

        _init_additional_context = additional_context_for_prompt
        _decor_additional_context = agent_class_config.get('additional_context_for_prompt')
        final_additional_context = _init_additional_context if _init_additional_context is not None else _decor_additional_context
        
        if _init_full_system_prompt is not None:
            self.system_prompt = _init_full_system_prompt
            logger.info(f"Agent '{self.name}': Using full system prompt provided via __init__.")
        elif _decor_full_system_prompt is not None:
            self.system_prompt = _decor_full_system_prompt
            logger.info(f"Agent '{self.name}': Using full system prompt provided via @agent decorator.")
        else:
            logger.info(f"Agent '{self.name}': Constructing system prompt using DEFAULT_BASE_SYSTEM_PROMPT and agent-specific additions.")
            self.system_prompt = get_system_prompt(
                agent_name=self.name,
                tool_manager=self.tool_manager,
                examples=effective_examples,
                custom_instructions=final_custom_instructions,
                additional_context=final_additional_context
            )
        
        # Reasoning Config Precedence: __init__ arg (if not default) > decorator > __init__ signature default

        # enable_reasoning
        _init_enable_reasoning = enable_reasoning
        _decor_enable_reasoning = agent_class_config.get('enable_reasoning')
        if _init_enable_reasoning is not False: # Checks if __init__ arg was explicitly True
            self.enable_reasoning = _init_enable_reasoning
        elif _decor_enable_reasoning is not None:
            self.enable_reasoning = _decor_enable_reasoning
        else:
            self.enable_reasoning = False # Fallback to __init__ signature default

        # reasoning_llm_config
        _init_reasoning_llm_config = reasoning_llm_config
        _decor_reasoning_llm_config = agent_class_config.get('reasoning_llm_config')
        if _init_reasoning_llm_config is not None:
            self.reasoning_llm_config = _init_reasoning_llm_config
        elif _decor_reasoning_llm_config is not None:
            self.reasoning_llm_config = _decor_reasoning_llm_config
        else:
            self.reasoning_llm_config = None # Fallback

        # reasoning_max_thought_steps
        _init_max_steps = reasoning_max_thought_steps
        _decor_max_steps = agent_class_config.get('reasoning_max_thought_steps')
        if _init_max_steps != 3: # Checks if __init__ arg is not the default
            self.reasoning_max_thought_steps = _init_max_steps
        elif _decor_max_steps is not None:
            self.reasoning_max_thought_steps = _decor_max_steps
        else:
            self.reasoning_max_thought_steps = 3 # Fallback

        # reasoning_prompt_template
        _formatted_default_reasoning_prompt = DEFAULT_NATIVE_REASONING_PROMPT_TEMPLATE.format(
            max_thought_steps=self.reasoning_max_thought_steps
        )
        _init_reasoning_prompt_template = reasoning_prompt_template
        _decor_reasoning_prompt_template = agent_class_config.get('reasoning_prompt_template')

        if _init_reasoning_prompt_template is not None:
            self.reasoning_prompt_template = _init_reasoning_prompt_template
        elif _decor_reasoning_prompt_template is not None:
            self.reasoning_prompt_template = _decor_reasoning_prompt_template
        else:
            self.reasoning_prompt_template = _formatted_default_reasoning_prompt
        
        self._reasoning_llm_service_instance: Optional[LLMService] = None
        self._active_tool_call_tasks: dict[str, asyncio.Task] = {}

        # --- SELF-REFLECTION PARAMS FOR __init__ ---
        _init_enable_self_reflection = enable_self_reflection
        _decor_enable_self_reflection = agent_class_config.get('enable_self_reflection')
        if _init_enable_self_reflection is not False: # If True passed to __init__
            self.enable_self_reflection = _init_enable_self_reflection
        elif _decor_enable_self_reflection is not None: # Check decorator
            self.enable_self_reflection = _decor_enable_self_reflection
        else: # Default from __init__ signature
            self.enable_self_reflection = False

        _init_reflection_llm_config = reflection_llm_config
        _decor_reflection_llm_config = agent_class_config.get('reflection_llm_config')
        if _init_reflection_llm_config is not None:
            self.reflection_llm_config = _init_reflection_llm_config
        elif _decor_reflection_llm_config is not None:
            self.reflection_llm_config = _decor_reflection_llm_config
        else:
            # No specific init arg, no decorator value, so use None.
            # _get_reflection_llm_service will then use DEFAULT_REFLECTION_LLM_CONFIG
            self.reflection_llm_config = None 

        _init_reflection_prompt_template = reflection_prompt_template
        _decor_reflection_prompt_template = agent_class_config.get('reflection_prompt_template')
        if _init_reflection_prompt_template is not None:
            self.reflection_prompt_template = _init_reflection_prompt_template
        elif _decor_reflection_prompt_template is not None:
            self.reflection_prompt_template = _decor_reflection_prompt_template
        else:
            self.reflection_prompt_template = DEFAULT_SELF_REFLECTION_PROMPT_TEMPLATE # From prompts.py
            
        self._reflection_llm_service_instance: Optional[LLMService] = None # Cache for reflection LLM service


        logger.info(
            "Agent initialized with injected dependencies",
            event=LogEventType.SYSTEM_INFO,
            agent=self.name,
            data={
                "llm_config": self.llm_config,
                "system_prompt_length": (len(self.system_prompt) if self.system_prompt else 0),
                "examples_count": len(effective_examples) if effective_examples else 0,
                "tool_manager_id": id(self.tool_manager),
                "call_tracker_id": id(self.call_tracker),
                "reasoning_enabled": self.enable_reasoning,
                "reasoning_max_thought_steps": self.reasoning_max_thought_steps,
                "self_reflection_enabled": self.enable_self_reflection, # Log new config
            },
        )

    def _get_reasoning_llm_service(self) -> LLMService:
        """
        Provides an LLMService instance for reasoning.
        Caches the instance after first creation.
        """
        if self._reasoning_llm_service_instance:
            return self._reasoning_llm_service_instance

        config_to_use = self.reasoning_llm_config 
        
        if not config_to_use:
            config_to_use = self.llm_config.copy() 
            if 'model' not in config_to_use: 
                 config_to_use['model'] = self.llm_config.get('model', "o4-mini") 
            logger.info(f"Agent '{self.name}': Reasoning LLM config not specified or incomplete, "
                        f"deriving/defaulting. Effective Model for Reasoning: {config_to_use.get('model')}")
        else:
            if 'model' not in config_to_use:
                config_to_use['model'] = self.llm_config.get('model', "o4-mini")
                logger.info(f"Agent '{self.name}': Reasoning LLM config provided but 'model' was missing. "
                            f"Defaulting model for reasoning to: {config_to_use.get('model')}")

        if hasattr(self.llm_service, 'client') and isinstance(self.llm_service, OpenAICompletionService):
            self._reasoning_llm_service_instance = OpenAICompletionService(
                client=self.llm_service.client 
            )
            logger.info(f"Agent '{self.name}': Initialized dedicated LLM service for reasoning using shared client. Config: {config_to_use}")
        else:
            logger.warning(f"Agent '{self.name}': Reasoning LLM service is falling back to use the main LLM service instance. "
                           "Ensure it can handle varied LLM configurations if needed for reasoning.")
            self._reasoning_llm_service_instance = self.llm_service

        return self._reasoning_llm_service_instance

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
        Call a tool with validated arguments and handle retries and errors using RetryManager.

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

        # 1. Prepare parameters for RetryManager.configure_retry
        retry_params_from_tool = {
            "strategy": tool_instance.retry_strategy,
            "max_retries": tool_instance.max_retries,
            "retry_delay": tool_instance.retry_delay,
            "backoff_factor": tool_instance.backoff_factor,
            "retry_on_exceptions": tool_instance.retry_on_exceptions,
            "max_retry_time": tool_instance.max_retry_time,
        }
        active_retry_params = {k: v for k, v in retry_params_from_tool.items() if v is not None}
        
        retry_config = RetryManager.configure_retry(**active_retry_params)

        attempt_details_wrapper = {"current_attempt_number": 0, "last_attempt_call_id": None}

        # 2. Define the core execution logic for a single attempt
        async def attempt_tool_call():
            """
            Executes a single attempt to call the tool.

            This function handles:
            - Incrementing the attempt counter.
            - Starting a new call tracking entry for this attempt.
            - Logging the start of the attempt.
            - Preparing arguments and invoking the tool instance.
            - Logging the end of the attempt (success or failure).
            - Ending the call tracking entry.
            - Returning the tool's output and the attempt's call ID on success.
            - Raising an exception on failure for the RetryManager to handle.
            """
            attempt_details_wrapper["current_attempt_number"] += 1
            current_attempt_no = attempt_details_wrapper["current_attempt_number"]
            
            attempt_call_id = self.call_tracker.start_call(
                call_type=callable_type, 
                parent_execution_id=parent_execution_id, 
                agent_name=self.name,
                tool_name=tool_name
            )
            attempt_details_wrapper["last_attempt_call_id"] = attempt_call_id

            try:
                with logger.with_context(call_id=attempt_call_id, agent=self.name, tool=tool_name):
                    tracer.log(
                        (LogEventType.TOOL_START if callable_type == "tool" else LogEventType.AGENT_CALL_START),
                        {
                            "tool_name": tool_name, "arguments": validated_args, "is_sub_agent": is_sub_agent,
                            "attempt": current_attempt_no,
                            **({"llm_tool_call_id": tool_call_id} if tool_call_id else {})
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
                           tool_kwargs["conversation_id"] = conversation_id
                        tool_kwargs["execution_id"] = attempt_call_id 
                    
                    tool_output = await tool_instance(**tool_kwargs)

                    log_event = (LogEventType.TOOL_END if callable_type == "tool" else LogEventType.AGENT_CALL_END)
                    log_data = {"tool_name": tool_name, "status": "success"}
                    if not (is_sub_agent and isinstance(tool_output, AsyncGenerator)):
                        res_str = str(tool_output) if tool_output is not None else "None"
                        log_data["result_preview"] = res_str[:100] + ("..." if len(res_str) > 100 else "")
                    tracer.log(log_event, log_data, agent=self.name, tool=tool_name)
                    
                    self.call_tracker.end_call(execution_id=attempt_call_id, result=tool_output)
                    return tool_output, attempt_call_id 

            except Exception as e:
                logger.warning(
                    f"Attempt {current_attempt_no} for tool '{tool_name}' (CallID: {attempt_call_id}, LLM ID: {tool_call_id}) failed: {type(e).__name__}: {e}",
                    exc_info=False, 
                )
                log_event = (LogEventType.TOOL_ERROR if callable_type == "tool" else LogEventType.AGENT_ERROR)
                tracer.log(
                    log_event,
                    {
                        "tool_name": tool_name, "error": str(e), "error_type": type(e).__name__,
                        "attempt": current_attempt_no,
                        **({"llm_tool_call_id": tool_call_id} if tool_call_id else {})
                    },
                    agent=self.name, tool=tool_name,
                )
                self.call_tracker.end_call(execution_id=attempt_call_id, error=e)
                raise e

        # --- Execute with RetryManager ---
        final_tool_output = None
        successful_attempt_call_id = None

        try:
            # RetryManager.execute_with_retry will call attempt_tool_call.
            # If attempt_tool_call succeeds, its return value ((tool_output, attempt_call_id)) is returned.
            final_tool_output, successful_attempt_call_id = await RetryManager.execute_with_retry(
                attempt_tool_call, 
                retry_config,
            )
            
            # --- Process Successful Result ---
            if is_sub_agent and isinstance(final_tool_output, AsyncGenerator):
                return final_tool_output, successful_attempt_call_id, callable_type
            else:
                tool_response = ToolResponse(
                    name=tool_name,
                    result=final_tool_output,
                    call_id=successful_attempt_call_id, 
                    llm_tool_call_id=tool_call_id,
                    conversation_id=conversation_id,
                    error=None,
                    error_type=None,
                )
                return tool_response, successful_attempt_call_id, callable_type

        except ToolRetryFailedError as e_retry_failed:
            last_attempt_id_from_wrapper = attempt_details_wrapper["last_attempt_call_id"]
            logger.error(
                f"Tool '{tool_name}' (LLM ID: {tool_call_id}) definitively failed after {e_retry_failed.attempts} attempts. "
                f"The CallID of the last attempt was: {last_attempt_id_from_wrapper}. "
                f"The final error encountered was: {type(e_retry_failed.last_exception).__name__}: {e_retry_failed.last_exception}",
                exc_info=False 
            )

            error_message = str(e_retry_failed.last_exception) if e_retry_failed.last_exception else e_retry_failed.message
            error_type_str = type(e_retry_failed.last_exception).__name__ if e_retry_failed.last_exception else "ToolRetryFailedError"
            
            error_details_for_response = {"attempts": e_retry_failed.attempts}
            if hasattr(e_retry_failed.last_exception, 'details') and e_retry_failed.last_exception.details:
                if isinstance(e_retry_failed.last_exception.details, dict):
                    error_details_for_response.update(e_retry_failed.last_exception.details)
                else:
                    error_details_for_response['original_exception_details'] = str(e_retry_failed.last_exception.details)

            tool_response = ToolResponse(
                name=tool_name, 
                result=None, 
                call_id=last_attempt_id_from_wrapper,
                llm_tool_call_id=tool_call_id, 
                conversation_id=conversation_id,
                error=error_message, 
                error_type=error_type_str,
                details=error_details_for_response
            )
            return tool_response, last_attempt_id_from_wrapper, callable_type

        except Exception as e_unexpected:
            last_attempt_id_unexpected = attempt_details_wrapper["last_attempt_call_id"]
            logger.error(
                f"Unexpected error related to tool '{tool_name}' (LLM ID: {tool_call_id}, Last Known Attempt CallID: {last_attempt_id_unexpected}): {type(e_unexpected).__name__}: {e_unexpected}",
                exc_info=True 
            )
            
            if last_attempt_id_unexpected:
                call_entry = self.call_tracker.get_call_by_id(last_attempt_id_unexpected)
                if call_entry and not call_entry.get('end_time'): 
                     logger.warning(f"Safeguard: Ending call_tracker entry {last_attempt_id_unexpected} due to unexpected error in call_tool's outer scope.")
                     self.call_tracker.end_call(execution_id=last_attempt_id_unexpected, error=e_unexpected)
            
            tool_response = ToolResponse(
                 name=tool_name, 
                 result=None, 
                 call_id=last_attempt_id_unexpected,
                 llm_tool_call_id=tool_call_id, 
                 conversation_id=conversation_id,
                 error=str(e_unexpected), 
                 error_type=type(e_unexpected).__name__
            )
            return tool_response, last_attempt_id_unexpected, callable_type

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
        history: list[dict | HistoryMessage] | None = None,
        stream: bool = True,
        parent_call_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
    ) -> Union[AgentResponse, AsyncGenerator[dict[str, Any], None]]:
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
            message=message,
        )

        # This 'final_history_for_llm' is the context *before* the agent's main response generation
        # but *after* any initial reasoning. It's used by both ConversationManager and Self-Reflection.
        final_history_for_llm: List[Dict[str, Any]] = []

        with logger.with_context(
            conversation_id=conversation_id,
            message_id=current_message_id,
            call_id=agent_run_call_id,
            agent=self.name
        ):
            try:
                # Perform Reasoning (if enabled)
                injected_reasoning_messages = []
                if self.enable_reasoning:
                    history_list_of_dicts_for_reasoning = []
                    if history:
                        for item in (history or []): # Ensure history is not None before iterating
                            if isinstance(item, dict):
                                history_list_of_dicts_for_reasoning.append(item)
                            elif hasattr(item, 'model_dump'):
                                history_list_of_dicts_for_reasoning.append(item.model_dump(mode='json', exclude_none=True))
                            else:
                                logger.warning(f"Agent '{self.name}': Skipping unknown history item type for reasoning: {type(item)}")


                    # Pass the main agent_run_call_id as the parent for the reasoning phase's call_tracker entry
                    injected_reasoning_messages = await self._perform_reasoning(
                        current_message_text=message,
                        history_for_reasoning=history_list_of_dicts_for_reasoning,
                        parent_agent_run_call_id=agent_run_call_id 
                    )
                    if injected_reasoning_messages:
                        logger.info(f"Agent '{self.name}': Reasoning phase completed, {len(injected_reasoning_messages)} messages injected.")

                # Prepare History for Main LLM Call (ConversationManager)
                if history: 
                    for item_from_history in history:
                        item_dict = {}
                        if isinstance(item_from_history, dict): item_dict = item_from_history
                        elif hasattr(item_from_history, 'model_dump'): item_dict = item_from_history.model_dump(mode='json', exclude_none=True)
                        else: continue
                        
                        role_str = item_dict.get("role")
                        if isinstance(role_str, Enum): role_str = role_str.value
                        if not role_str or not isinstance(role_str, str): continue
                        
                        llm_hist_message: Dict[str, Any] = {"role": role_str, "content": item_dict.get("content", "")}
                        if role_str == MessageRole.ASSISTANT.value: 
                            if item_dict.get("tool_calls"): llm_hist_message["tool_calls"] = item_dict["tool_calls"]
                            if llm_hist_message.get("tool_calls") and llm_hist_message.get("content") is None: llm_hist_message["content"] = ""
                        elif role_str == MessageRole.TOOL.value: 
                            if item_dict.get("tool_call_id"): llm_hist_message["tool_call_id"] = item_dict["tool_call_id"]
                        final_history_for_llm.append(llm_hist_message)
                
                if injected_reasoning_messages: 
                    final_history_for_llm.extend(injected_reasoning_messages)

                # Execute Main Conversation Turn via ConversationManager
                convo_manager = Conversation( 
                    agent_name=self.name, agent_id=agent_run_call_id,
                    llm_service=self.llm_service, tool_manager=self.tool_manager,
                    system_prompt=self.system_prompt, llm_config=self.llm_config,
                    tool_executor=self.call_tool
                )

                if stream:
                    response_gen_from_convo_mgr = await convo_manager.run(
                        message=message, history=final_history_for_llm,
                        conversation_id=conversation_id, message_id=current_message_id,
                        parent_call_id=agent_run_call_id, 
                        stream=True
                    )
                    
                    async def stream_aggregator_and_reflector_wrapper():
                        all_chunks_for_user = []
                        full_streamed_content_parts = []
                        agent_response_for_tracker: Optional[AgentResponse] = None

                        try:
                            # Yield chunks from ConversationManager as they arrive
                            # while also aggregating primary content for reflection.
                            async for chunk in response_gen_from_convo_mgr:
                                yield chunk # Stream the chunk immediately
                                # Aggregate only primary content from the current agent's LLM turn
                                # The ConversationManager's chunks should have context to help differentiate,
                                # but for now, we assume 'content' chunks not otherwise part of a tool/sub-agent
                                # are primary. This relies on ConversationManager yielding its own LLM content directly.
                                if chunk.get("type") == ChunkType.CONTENT.value and \
                                   chunk.get("role") == MessageRole.ASSISTANT.value and \
                                   isinstance(chunk.get("content"), str) and \
                                   not chunk.get("tool_call_id") and \
                                   (not chunk.get("execution_context") or chunk.get("execution_context", {}).get('agent_name') == self.name): # Ensure it's from this agent
                                    full_streamed_content_parts.append(chunk.get("content"))

                            aggregated_content_for_reflection = "".join(full_streamed_content_parts)

                            if self.enable_self_reflection and aggregated_content_for_reflection:
                                try:
                                    logger.info(f"Agent '{self.name}' (stream - post-aggregation): Initiating self-reflection.")
                                    reflection_assessment: Optional[ReflectionResponse] = await self._perform_self_reflection(
                                        original_user_query=message,
                                        conversation_history=final_history_for_llm, 
                                        agent_answer=aggregated_content_for_reflection,
                                        parent_agent_run_call_id=agent_run_call_id
                                    )
                                    if reflection_assessment and not reflection_assessment.is_response_adequate:
                                        logger.warning(f"Agent '{self.name}' (stream): Self-reflection flagged issues. Attempting to generate refined follow-up. Feedback: {reflection_assessment.critique_summary}")
                                        
                                        refinement_prompt_messages = [
                                            {"role": "system", "content": "You are an expert response refiner. Based on a critique of a previous answer that was just streamed to a user, provide a concise follow-up message that corrects or improves upon it. If the critique suggests missing information, provide that information. If it suggests rephrasing, offer a better phrasing. Start directly with the corrective or additive information. Do not refer to 'my previous answer' since the user just saw it."},
                                            {"role": "user", "content": f"The previous answer (already provided to the user) was:\n<previous_answer>\n{aggregated_content_for_reflection}\n</previous_answer>\n\nThe critique is:\n<critique>\n{reflection_assessment.suggested_improvement or reflection_assessment.critique_summary}\n</critique>\n\nPlease provide only the corrective or additive information as a follow-up message."}
                                        ]
                                        refinement_llm_service = self.llm_service
                                        refinement_config = self.llm_config.copy()

                                        try:
                                            async for refined_chunk_obj in refinement_llm_service.create_stream(
                                                messages=refinement_prompt_messages,
                                                model=refinement_config.get('model'),
                                                temperature=refinement_config.get('temperature', 0.2) # Slightly higher temp for generation
                                            ):
                                                if refined_chunk_obj.choices and refined_chunk_obj.choices[0].delta and refined_chunk_obj.choices[0].delta.content:
                                                    refined_content_part = refined_chunk_obj.choices[0].delta.content
                                                    yield { # Yield this as new content
                                                        "type": ChunkType.CONTENT.value, "role": MessageRole.ASSISTANT.value,
                                                        "content": refined_content_part, "conversation_id": conversation_id,
                                                        "message_id": current_message_id, # Consider a sub-ID or flag
                                                        "is_refinement": True 
                                                    }
                                                    aggregated_content_for_reflection += refined_content_part
                                        except Exception as e_refine_stream_inner:
                                            logger.error(f"Agent '{self.name}' (stream): Error during refined follow-up generation: {e_refine_stream_inner}. Falling back to simple note.", exc_info=True)
                                            fallback_note = f"\n\n[Self-Correction Note (refinement error): {reflection_assessment.suggested_improvement or reflection_assessment.critique_summary}]"
                                            yield {"type": ChunkType.CONTENT.value, "role": MessageRole.ASSISTANT.value, "content": fallback_note, "conversation_id": conversation_id, "message_id": current_message_id}
                                            aggregated_content_for_reflection += fallback_note
                                    elif reflection_assessment and reflection_assessment.is_response_adequate:
                                        logger.info(f"Agent '{self.name}' (stream): Self-reflection deemed response adequate. Summary: {reflection_assessment.critique_summary}")
                                except Exception as e_reflect_stream:
                                    logger.error(f"Agent '{self.name}' (stream): Error during self-reflection: {e_reflect_stream}. Proceeding with original response.", exc_info=True)

                            agent_response_for_tracker = AgentResponse(
                                content=aggregated_content_for_reflection if aggregated_content_for_reflection else "Streamed response ended.",
                                message_id=current_message_id, conversation_id=conversation_id
                            )
                            self.call_tracker.end_call(execution_id=agent_run_call_id, result=agent_response_for_tracker)

                        except Exception as e_wrapper_stream:
                            logger.error(f"Error in stream_aggregator_and_reflector_wrapper for agent '{self.name}': {e_wrapper_stream}", exc_info=True)
                            self.call_tracker.end_call(execution_id=agent_run_call_id, error=str(e_wrapper_stream))
                            yield create_error_chunk(
                                error_message=f"Error during stream processing: {str(e_wrapper_stream)}",
                                error_type=type(e_wrapper_stream).__name__,
                                conversation_id=conversation_id, message_id=current_message_id
                            )
                            yield {"type": ChunkType.STREAM_END.value, "role": MessageRole.ASSISTANT.value, 
                                   "conversation_id": conversation_id, "message_id": current_message_id, "error": str(e_wrapper_stream)}
                    
                    return stream_aggregator_and_reflector_wrapper()
                
                else: # Non-streaming path
                    agent_response_obj: AgentResponse = await convo_manager.run(
                        message=message, history=final_history_for_llm,
                        conversation_id=conversation_id, message_id=current_message_id,
                        parent_call_id=agent_run_call_id, 
                        stream=False
                    )
                    
                    if self.enable_self_reflection and agent_response_obj and agent_response_obj.content:
                        try:
                            logger.info(f"Agent '{self.name}' (non-stream): Initiating self-reflection.")
                            reflection_assessment: Optional[ReflectionResponse] = await self._perform_self_reflection(
                                original_user_query=message,
                                conversation_history=final_history_for_llm, 
                                agent_answer=agent_response_obj.content,
                                parent_agent_run_call_id=agent_run_call_id
                            )
                            if reflection_assessment:
                                logger.info(f"Agent '{self.name}' (non-stream): Self-reflection. Adequate: {reflection_assessment.is_response_adequate}, Summary: '{reflection_assessment.critique_summary}'")
                                if not reflection_assessment.is_response_adequate:
                                    logger.warning(f"Agent '{self.name}' (non-stream): Self-reflection flagged issues. Attempting to refine. Feedback: {reflection_assessment.critique_summary}")
                                    refinement_prompt_messages = [
                                        {"role": "system", "content": "You are an expert response refiner. Your task is to improve a previous answer based on a critique. Integrate the feedback seamlessly and provide only the revised, complete answer."},
                                        {"role": "user", "content": f"My previous answer was:\n<previous_answer>\n{agent_response_obj.content}\n</previous_answer>\n\nThe critique is:\n<critique>\n{reflection_assessment.suggested_improvement or reflection_assessment.critique_summary}\n</critique>\n\nPlease provide a revised and improved answer that incorporates this feedback. Output only the improved answer itself."}
                                    ]
                                    refinement_llm_service = self.llm_service
                                    refinement_config = self.llm_config.copy()

                                    try:
                                        refined_completion = await refinement_llm_service.create_completion(
                                            messages=refinement_prompt_messages,
                                            model=refinement_config.get('model'),
                                            temperature=refinement_config.get('temperature', 0.1) # Lower temp for direct refinement
                                        )
                                        if refined_completion.choices and refined_completion.choices[0].message and refined_completion.choices[0].message.content:
                                            refined_answer = refined_completion.choices[0].message.content.strip()
                                            logger.info(f"Agent '{self.name}' (non-stream): Successfully refined answer based on self-reflection.")
                                            agent_response_obj.content = refined_answer
                                        else:
                                            logger.warning(f"Agent '{self.name}' (non-stream): Refinement LLM call did not produce content. Appending original critique as note.")
                                            agent_response_obj.content += (f"\n\n[Self-Correction Note (refinement failed): {reflection_assessment.suggested_improvement or reflection_assessment.critique_summary}]")
                                    except Exception as e_refine_inner:
                                        logger.error(f"Agent '{self.name}' (non-stream): Error during answer refinement: {e_refine_inner}. Appending original critique as note.", exc_info=True)
                                        agent_response_obj.content += (f"\n\n[Self-Correction Note (refinement error): {reflection_assessment.suggested_improvement or reflection_assessment.critique_summary}]")
                            else:
                                 logger.warning(f"Agent '{self.name}' (non-stream): Self-reflection did not return an assessment.")
                        except Exception as e_reflect_non_stream:
                            logger.error(f"Agent '{self.name}' (non-stream): Error during self-reflection: {e_reflect_non_stream}. Proceeding with original response.", exc_info=True)
                            
                    self.call_tracker.end_call(execution_id=agent_run_call_id, result=agent_response_obj)
                    logger.info(f"Agent run for '{self.name}' completed (non-streaming). Run ID: {agent_run_call_id}")
                    return agent_response_obj

            except Exception as e: 
                self.call_tracker.end_call(execution_id=agent_run_call_id, error=str(e))
                logger.error(f"Critical error in agent run for '{self.name}': {str(e)}", exc_info=True)
                if not stream:
                    return AgentResponse(
                        content=f"An error occurred during agent processing: {str(e)}",
                        message_id=current_message_id, conversation_id=conversation_id,
                        error=str(e), error_type=type(e).__name__
                    )
                else:
                    # For streaming errors, return an async generator that yields the error chunks
                    async def _error_generator_for_run_exception():
                        yield create_error_chunk(
                            error_message=f"An error occurred during agent processing: {str(e)}",
                            error_type=type(e).__name__,
                            conversation_id=conversation_id, message_id=current_message_id
                        )
                        yield {
                            "type": ChunkType.STREAM_END.value,
                            "role": MessageRole.ASSISTANT.value,
                            "conversation_id": conversation_id,
                            "message_id": current_message_id,
                            "error": str(e)
                        }
                    return _error_generator_for_run_exception()

    async def _perform_reasoning(
        self,
        current_message_text: str,
        history_for_reasoning: list[dict], # Expects list of OpenAI-like message dicts
        parent_agent_run_call_id: Optional[str] = None # For call_tracker nesting
    ) -> list[dict]: # Returns list of OpenAI-like message dicts
        """
        Performs native text reasoning.
        Returns a list of message dictionaries (usually one) to be injected into history.
        """
        if not self.enable_reasoning:
            return []

        reasoning_llm_service = self._get_reasoning_llm_service()
        # Use reasoning_llm_config if provided, else main llm_config, or a hardcoded default if neither
        current_reasoning_llm_config = self.reasoning_llm_config or self.llm_config
        if not current_reasoning_llm_config: 
            current_reasoning_llm_config = {"model": "o4-mini", "temperature": 0.3}
            logger.warning(f"Agent '{self.name}': No LLM config found for reasoning, using hardcoded default: {current_reasoning_llm_config}")

        injected_messages = []
        reasoning_call_id = self.call_tracker.start_call(
            call_type="reasoning_phase", 
            parent_execution_id=parent_agent_run_call_id,
            agent_name=self.name,
            message=f"Reasoning for: {current_message_text[:100]}"
        )
        
        with logger.with_context(call_id=reasoning_call_id, agent=self.name):
            try:
                logger.info(f"Performing 'native_text' reasoning for agent '{self.name}'.")
                
                system_prompt_content = self.reasoning_prompt_template

                messages_for_llm = [
                    {"role": "system", "content": system_prompt_content}
                ]
                messages_for_llm.extend(history_for_reasoning)
                messages_for_llm.append({"role": "user", "content": current_message_text}) 

                completion_model = current_reasoning_llm_config.get('model')
                completion_temp = current_reasoning_llm_config.get('temperature')

                completion = await reasoning_llm_service.create_completion(
                    messages=messages_for_llm,
                    model=completion_model,
                    temperature=completion_temp
                )

                if completion.choices and completion.choices[0].message and completion.choices[0].message.content:
                    reasoning_text_raw = completion.choices[0].message.content.strip()
                    
                    think_match = re.search(r"<thinking>(.*?)</thinking>", reasoning_text_raw, re.DOTALL | re.IGNORECASE)
                    if think_match:
                        extracted_thought = think_match.group(1).strip()
                        logger.debug(f"Extracted thought from <thinking> tags for '{self.name}': {extracted_thought[:100]}...")
                    else:
                        extracted_thought = reasoning_text_raw 
                        logger.debug(f"No <thinking> tags found in reasoning for '{self.name}', using full text: {extracted_thought[:100]}...")

                    if extracted_thought:
                        reasoning_message_dict = {
                            "role": MessageRole.ASSISTANT.value, 
                            "content": f"<thinking>\n{extracted_thought}\n</thinking>",
                        }
                        injected_messages.append(reasoning_message_dict)
                        logger.info(f"Native text reasoning produced content for '{self.name}'. Length: {len(extracted_thought)}")
                    else:
                        logger.info(f"Native text reasoning for '{self.name}' produced no usable content after extraction.")
                else:
                    logger.warning(f"Native text reasoning LLM call for '{self.name}' returned no content.")
                
                self.call_tracker.end_call(execution_id=reasoning_call_id, result={"type": "native_text", "injected_message_count": len(injected_messages)})
                return injected_messages
            except Exception as e:
                logger.error(f"Error during 'native_text' reasoning phase for '{self.name}': {e}", exc_info=True)
                self.call_tracker.end_call(execution_id=reasoning_call_id, error=str(e))
                return [] 

    # --- Helper for Reflection LLM Service ---
    def _get_reflection_llm_service(self) -> LLMService:
        """
        Provides an LLMService instance for self-reflection/verification.
        Caches the instance after first creation.
        Uses self.reflection_llm_config, then DEFAULT_REFLECTION_LLM_CONFIG, 
        then main llm_config as fallbacks for configuration.
        """
        if self._reflection_llm_service_instance:
            return self._reflection_llm_service_instance

        config_to_use = None
        source_of_config = "unknown"

        if self.reflection_llm_config:
            config_to_use = self.reflection_llm_config
            source_of_config = "agent-specific reflection_llm_config"
        elif DEFAULT_REFLECTION_LLM_CONFIG: # Check if it's not None or empty
            config_to_use = DEFAULT_REFLECTION_LLM_CONFIG.copy() # Use a copy
            source_of_config = "framework DEFAULT_REFLECTION_LLM_CONFIG"
        else: # Ultimate fallback to main agent's LLM config if no specific reflection config found
            config_to_use = self.llm_config.copy()
            source_of_config = "main agent_llm_config as fallback"
            logger.warning(f"Agent '{self.name}': No specific reflection LLM config found. "
                           f"Falling back to main agent's LLM config for reflection. This may not be ideal.")

        # Ensure the chosen config has a model, defaulting if necessary
        if 'model' not in config_to_use:
            original_model_source = config_to_use.get('model')
            # Default to "o4-mini" or any other sensible default for reflection
            config_to_use['model'] = self.llm_config.get('model', "o4-mini") 
            logger.warning(f"Agent '{self.name}': 'model' missing in {source_of_config} for reflection. "
                           f"Original value: '{original_model_source}'. Defaulting to '{config_to_use['model']}'.")
        
        logger.info(f"Agent '{self.name}': Using LLM config from '{source_of_config}' for self-reflection. "
                    f"Effective Model: {config_to_use.get('model')}, Temp: {config_to_use.get('temperature')}")

        # Instantiate the LLM service for reflection
        # Assumption: Reusing the client from the main llm_service if possible
        if hasattr(self.llm_service, 'client') and isinstance(self.llm_service, OpenAICompletionService):
            self._reflection_llm_service_instance = OpenAICompletionService(
                client=self.llm_service.client
                # Potentially pass different retry configs if reflection calls need them
            )
            logger.info(f"Agent '{self.name}': Initialized dedicated LLM service for self-reflection using shared client.")
        else:
            logger.warning(f"Agent '{self.name}': Self-reflection LLM service is falling back to use the main LLM service instance. "
                           "Ensure it can handle varied LLM configurations if needed for reflection.")
            self._reflection_llm_service_instance = self.llm_service # Fallback to main service instance

        return self._reflection_llm_service_instance

    # --- Self-Reflection Method ---
    async def _perform_self_reflection(
        self,
        original_user_query: str,
        conversation_history: List[Dict[str, Any]], # List of OpenAI-formatted message dicts
        agent_answer: str,
        parent_agent_run_call_id: Optional[str] = None # For call_tracker nesting
    ) -> Optional[ReflectionResponse]:
        """
        Performs a self-reflection step on the agent's proposed answer using another LLM call.

        Args:
            original_user_query: The initial query from the user for this turn.
            conversation_history: The conversation history leading up to the agent's answer
                                  (including system prompt, user messages, assistant messages,
                                   tool calls/responses, and any injected reasoning).
            agent_answer: The agent's proposed final answer string for the current turn.
            parent_agent_run_call_id: The call_id of the main agent's run.

        Returns:
            A ReflectionResponse object if successful, None otherwise.
        """
        if not self.enable_self_reflection:
            logger.debug(f"Agent '{self.name}': Self-reflection is disabled. Skipping.")
            return None

        reflection_llm_service = self._get_reflection_llm_service()
        
        # Get the LLM config for reflection: instance config -> default reflection config -> main agent config
        current_reflection_llm_config = self.reflection_llm_config # Set in __init__
        if not current_reflection_llm_config: # Should have been defaulted in _get_reflection_llm_service logic path
            current_reflection_llm_config = DEFAULT_REFLECTION_LLM_CONFIG.copy() if DEFAULT_REFLECTION_LLM_CONFIG else self.llm_config.copy()
            if not current_reflection_llm_config: # Ultimate fallback if all else fails
                 current_reflection_llm_config = {"model": "o4-mini", "temperature": 0.1}
                 logger.warning(f"Agent '{self.name}': LLM config for reflection was not found, using hardcoded default: {current_reflection_llm_config}")
        
        prompt_template_to_use = self.reflection_prompt_template # Set in __init__

        # Prepare history text for the prompt
        history_text_parts = []
        for msg in conversation_history:
            role = msg.get("role", "unknown").capitalize()
            content = msg.get("content", "")
            if msg.get("tool_calls"):
                content += f"\nTool Calls: {json.dumps(msg.get('tool_calls'))}"
            history_text_parts.append(f"{role}: {content}")
        conversation_history_text = "\n".join(history_text_parts)

        formatted_reflection_prompt = prompt_template_to_use.format(
            original_user_query=original_user_query,
            conversation_history_text=conversation_history_text,
            agent_answer=agent_answer
        )

        reflection_messages = [
            # The DEFAULT_SELF_REFLECTION_PROMPT_TEMPLATE is a full user-message style prompt
            {"role": "user", "content": formatted_reflection_prompt}
        ]
        
        reflection_call_id = self.call_tracker.start_call(
            call_type="self_reflection_phase",
            parent_execution_id=parent_agent_run_call_id,
            agent_name=self.name, # The agent whose response is being reflected upon
            message=f"Self-reflecting on answer to: {original_user_query[:100]}"
        )

        with logger.with_context(call_id=reflection_call_id, agent=self.name):
            try:
                logger.info(f"Agent '{self.name}': Performing self-reflection on its answer.")
                
                reflection_model = current_reflection_llm_config.get('model', 'o4-mini')
                reflection_temp = current_reflection_llm_config.get('temperature', 0.1)

                completion = await reflection_llm_service.create_completion(
                    messages=reflection_messages,
                    model=reflection_model,
                    temperature=reflection_temp,
                    response_format={"type": "json_object"} # Crucial for getting JSON output
                )

                if completion.choices and completion.choices[0].message and completion.choices[0].message.content:
                    reflection_json_str = completion.choices[0].message.content.strip()
                    logger.debug(f"Agent '{self.name}': Raw self-reflection JSON string: {reflection_json_str}")
                    try:
                        # Clean up potential markdown ```json ... ``` block
                        if reflection_json_str.startswith("```json"):
                            reflection_json_str = reflection_json_str[7:]
                        if reflection_json_str.endswith("```"):
                            reflection_json_str = reflection_json_str[:-3]
                        reflection_json_str = reflection_json_str.strip()
                        
                        parsed_reflection = json.loads(reflection_json_str)
                        reflection_response = ReflectionResponse(**parsed_reflection)
                        
                        self.call_tracker.end_call(execution_id=reflection_call_id, result=reflection_response.model_dump())
                        logger.info(f"Agent '{self.name}': Self-reflection successful. Adequate: {reflection_response.is_response_adequate}")
                        return reflection_response
                    except (json.JSONDecodeError, ValidationError) as e:
                        logger.error(f"Agent '{self.name}': Failed to parse or validate self-reflection JSON: {e}. Raw output: {reflection_json_str}", exc_info=True)
                        self.call_tracker.end_call(execution_id=reflection_call_id, error=f"JSON Parse/Validation Error: {e}")
                        return None
                else:
                    logger.warning(f"Agent '{self.name}': Self-reflection LLM call returned no content.")
                    self.call_tracker.end_call(execution_id=reflection_call_id, result={"status": "No content from reflection LLM"})
                    return None

            except Exception as e:
                logger.error(f"Agent '{self.name}': Error during self-reflection phase: {e}", exc_info=True)
                self.call_tracker.end_call(execution_id=reflection_call_id, error=str(e))
                return None


