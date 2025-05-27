"""
This module defines the BaseAgent class, the foundational building block for
all autonomous agents within the framework. It orchestrates core agent behaviors
including initialization, reasoning, conversation management, self-reflection,
tool management, and agent interaction.

The BaseAgent uses lazy initialization to avoid circular imports and ensure
correct initialization order.
"""

import asyncio
import json
import uuid
import re
from collections.abc import AsyncGenerator
from typing import Any, TypedDict, Optional, Dict, List, Union, Callable, Tuple
import inspect
from enum import Enum
from functools import cached_property
from pydantic import BaseModel, Field, ValidationError

# Import prompts
from prompts import (
    get_system_prompt, 
    DEFAULT_NATIVE_REASONING_PROMPT, 
    DEFAULT_SELF_REFLECTION_PROMPT,
    DEFAULT_REFINEMENT_PROMPT,
    DEFAULT_BASE_SYSTEM_PROMPT,
    format_tools_section
)

# Import config constants
from core.config import (
    DEFAULT_AGENT_LLM_CONFIG, 
    DEFAULT_REFLECTION_LLM_CONFIG,
    DEFAULT_REASONING_LLM_CONFIG,
    DEFAULT_ENABLE_REASONING,
    DEFAULT_ENABLE_REFLECTION,
)

# Use direct import from the top-level package ('agent-server')
from error_handling import ToolNotFoundError, ToolRetryFailedError
from .base_tool import BaseTool
from .call_tracker import CallTracker
from .conversation.conversation_manager import Conversation

# Framework imports
from .enhanced_logger import LogEventType, get_logger
from .llm_service import LLMService, OpenAICompletionService
from .models import (
    AgentConfig,
    AgentResponse, 
    ToolResponse, 
    ChunkType, 
    create_error_chunk, 
    MessageRole, 
    HistoryMessage,
    ReasoningConfig,
    ReflectionConfig,
    ReflectionResponse,
)
from .openai_utils import (
    convert_to_openai_messages,
)
from .registry import agent_registry
from .tool_manager import ToolManager
from .request_tracer import tracer
from .retry_manager import RetryManager
from .services import ServiceRegistry

# Get the enhanced logger
logger = get_logger()

# Constants
MAX_DEPTH = 10
MAX_REFLECTION_ATTEMPTS = 3  # Maximum reflection retry attempts


# Define the structure for pending tool call data
class PendingToolCallData(TypedDict):
    name: str | None
    args_chunks: list[str]
    is_name_complete: bool


class OpenAIToolDefinition(TypedDict, total=False):
    type: str
    function: Dict[str, Any]


class BaseAgent:
    """
    Base class for modular agents, managing tools via ToolManager
    and handling execution logic. Dependencies like ToolManager and CallTracker
    are injected during initialization.
    """

    def __init__(self, name: str = None, **config_overrides):
        """
        Initialize the BaseAgent with minimal setup.
        
        Args:
            name: The name of the agent (uses class name if not provided)
            **config_overrides: Override any configuration or dependencies
                - llm_service: Override the LLM service
                - tool_manager: Override the tool manager  
                - call_tracker: Override the call tracker
                - Any AgentConfig fields (description, llm_config, etc.)
        """
        self.name = name or self._get_agent_name()
        self._config_overrides = config_overrides
        self._initialized = False
        
        # Initialize callback attributes
        self.on_tool_start: Optional[Callable] = None
        self.on_tool_end: Optional[Callable] = None
        
        # Log initialization (minimal - services not loaded yet)
        logger.debug(f"BaseAgent instance created (pre-init): {self.name}")
    
    def _get_agent_name(self) -> str:
        """Get agent name from decorator or class name."""
        if hasattr(self.__class__, '_agent_config'):
            return self.__class__._agent_config.get('name', self.__class__.__name__)
        return self.__class__.__name__
    
    @cached_property
    def llm_service(self) -> LLMService:
        """Get LLM service, lazy-loaded."""
        # Check if explicitly provided in constructor
        if 'llm_service' in self._config_overrides:
            return self._config_overrides['llm_service']
        
        # Get from registry
        try:
            return ServiceRegistry.get('llm_service', LLMService)
        except ValueError as e:
            raise RuntimeError(
                f"LLM service not available for agent '{self.name}'. "
                "Ensure services are initialized before creating agents."
            ) from e
    
    @cached_property
    def tool_manager(self) -> ToolManager:
        """Get tool manager, creating if needed."""
        # Check if explicitly provided
        if 'tool_manager' in self._config_overrides:
            return self._config_overrides['tool_manager']
        
        # Create new tool manager for this agent
        return ToolManager(agent_name=self.name)
    
    @cached_property
    def call_tracker(self) -> CallTracker:
        """Get call tracker, lazy-loaded."""
        # Check if explicitly provided
        if 'call_tracker' in self._config_overrides:
            return self._config_overrides['call_tracker']
        
        # Get from registry
        try:
            return ServiceRegistry.get('call_tracker', CallTracker)
        except ValueError as e:
            raise RuntimeError(
                f"Call tracker not available for agent '{self.name}'. "
                "Ensure services are initialized before creating agents."
            ) from e
    
    @cached_property
    def config(self) -> AgentConfig:
        """Build configuration from decorator + overrides."""
        decorator_config = getattr(self.__class__, '_agent_config', {})
        
        # Extract only config-related overrides (not service instances)
        config_keys = {
            'description', 'icon', 'llm_config', 'system_prompt',
            'custom_instructions', 'additional_context', 'examples',
            'enable_reasoning', 'reasoning_config', 'enable_self_reflection',
            'reflection_config'
        }
        config_overrides = {
            k: v for k, v in self._config_overrides.items() 
            if k in config_keys
        }
        
        # Helper to get value with precedence
        def _get_val(key: str, default: Any = None):
            # First check config_overrides, then decorator_config, then default
            # But ignore None values - treat them as "not set"
            if key in config_overrides and config_overrides[key] is not None:
                return config_overrides[key]
            elif key in decorator_config and decorator_config[key] is not None:
                return decorator_config[key]
            else:
                return default
        
        # Build config data
        config_data = {
            'name': self.name,
            'description': _get_val('description', ''),
            'icon': _get_val('icon'),
            'llm_config': _get_val('llm_config', DEFAULT_AGENT_LLM_CONFIG.copy()),
            'system_prompt': _get_val('system_prompt'),
            'custom_instructions': _get_val('custom_instructions'),
            'additional_context': _get_val('additional_context'),
            'examples': _get_val('examples'),
            'enable_reasoning': _get_val('enable_reasoning', DEFAULT_ENABLE_REASONING),
            'enable_self_reflection': _get_val('enable_self_reflection', DEFAULT_ENABLE_REFLECTION),
        }
        
        # Handle reasoning config if enabled
        if config_data['enable_reasoning']:
            if 'reasoning_config' in config_overrides:
                # If a full ReasoningConfig object is passed as an override, use it directly.
                # This is an advanced override scenario.
                config_data['reasoning_config'] = config_overrides['reasoning_config']
            elif decorator_config.get('enable_reasoning'):
                
                # Get llm_config for reasoning, ensuring it's not None
                reasoning_llm_cfg_value = decorator_config.get('reasoning_llm_config')
                actual_reasoning_llm_config = reasoning_llm_cfg_value if reasoning_llm_cfg_value is not None else DEFAULT_REASONING_LLM_CONFIG.copy()
                
                config_data['reasoning_config'] = ReasoningConfig(
                    llm_config=actual_reasoning_llm_config
                    # prompt_template is intentionally omitted here (defaults to None in ReasoningConfig)
                )
        
        # Handle reflection config if enabled  
        if config_data['enable_self_reflection']:
            if 'reflection_config' in config_overrides:
                config_data['reflection_config'] = config_overrides['reflection_config']
            elif decorator_config.get('enable_self_reflection'):
                # Build from decorator settings
                reflection_kwargs = {}
                if decorator_config.get('reflection_llm_config') is not None:
                    reflection_kwargs['llm_config'] = decorator_config['reflection_llm_config']
                if decorator_config.get('reflection_prompt_template') is not None:
                    reflection_kwargs['prompt_template'] = decorator_config['reflection_prompt_template']
                config_data['reflection_config'] = ReflectionConfig(**reflection_kwargs)
        
        return AgentConfig(**config_data)
    
    @cached_property
    def system_prompt(self) -> str:
        """Generate system prompt when needed, with current tools."""
        # If explicitly set in config, use that
        if self.config.system_prompt:
            return self.config.system_prompt
        
        # Otherwise generate with current tool list
        return get_system_prompt(
            agent_name=self.name,
            tool_manager=self.tool_manager,  # Will have current tools registered
            examples=self.config.examples,
            custom_instructions=self.config.custom_instructions,
            additional_context=self.config.additional_context
        )
    
    @property
    def description(self) -> str:
        """Get agent description."""
        return self.config.description
    
    @property
    def icon(self) -> Optional[str]:
        """Get agent icon."""
        return self.config.icon
    
    @property
    def llm_config(self) -> Dict[str, Any]:
        """Get LLM configuration."""
        return self.config.llm_config
    
    def _ensure_initialized(self) -> None:
        """Ensure agent is fully initialized before use, logs details once."""
        if not self._initialized:
            _ = self.llm_service
            _ = self.tool_manager
            _ = self.call_tracker
            _ = self.config
            
            # Log full initialization
            self._log_initialization()
            self._initialized = True
    
    def _log_initialization(self) -> None:
        """Log agent initialization with full details."""
        logger.info(
            f"Agent fully initialized: {self.name}",
            event=LogEventType.SYSTEM_INFO,
            agent=self.name,
            data={
                "llm_model": self.llm_config.get("model"),
                "tools_count": len(self.tool_manager.list_tools()),
                "reasoning_enabled": self.config.enable_reasoning,
                "reflection_enabled": self.config.enable_self_reflection,
            }
        )
    
    # def _get_reasoning_llm_service(self) -> LLMService:
    #     """
    #     Provides an LLMService instance for reasoning.
    #     Caches the instance after first creation.
    #     """
    #     if self._reasoning_llm_service_instance:
    #         return self._reasoning_llm_service_instance

    #     config_to_use = self.reasoning_llm_config 
        
    #     if not config_to_use:
    #         config_to_use = self.llm_config.copy() 
    #         if 'model' not in config_to_use: 
    #              config_to_use['model'] = self.llm_config.get('model', "o4-mini") 
    #         logger.info(f"Agent '{self.name}': Reasoning LLM config not specified or incomplete, "
    #                     f"deriving/defaulting. Effective Model for Reasoning: {config_to_use.get('model')}")
    #     else:
    #         if 'model' not in config_to_use:
    #             config_to_use['model'] = self.llm_config.get('model', "o4-mini")
    #             logger.info(f"Agent '{self.name}': Reasoning LLM config provided but 'model' was missing. "
    #                         f"Defaulting model for reasoning to: {config_to_use.get('model')}")

    #     if hasattr(self.llm_service, 'client') and isinstance(self.llm_service, OpenAICompletionService):
    #         self._reasoning_llm_service_instance = OpenAICompletionService(
    #             client=self.llm_service.client 
    #         )
    #         logger.info(f"Agent '{self.name}': Initialized dedicated LLM service for reasoning using shared client. Config: {config_to_use}")
    #     else:
    #         logger.warning(f"Agent '{self.name}': Reasoning LLM service is falling back to use the main LLM service instance. "
    #                        "Ensure it can handle varied LLM configurations if needed for reasoning.")
    #         self._reasoning_llm_service_instance = self.llm_service

    #     return self._reasoning_llm_service_instance

    # --- Tool Management (Delegated) ---
    def register_tool(self, tool_instance: BaseTool):
        """Registers a tool by delegating to the ToolManager, adding uniqueness check."""
        if not isinstance(tool_instance, BaseTool):
             raise TypeError("Object to register must be an instance of BaseTool.")

        if self.tool_manager.get_tool(tool_instance.name) is not None:
            # Raise ValueError if the tool name already exists for this agent
            raise ValueError(f"Duplicate tool name: Tool '{tool_instance.name}' is already registered for agent '{self.name}'.")

        # If check passes, delegate to ToolManager's registration
        self.tool_manager.register_tool(tool_instance)

    def list_tools(self, format: str = "openai") -> Union[List[str], List[OpenAIToolDefinition]]:
        """List available tools in the specified format."""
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
    ) -> AsyncGenerator[Union[dict[str, Any], AgentResponse], None]:
        """
        Execute the agent with the given message.
        
        Args:
            message: The user's message to process
            history: Optional conversation history
            stream: Whether to stream the response
            parent_call_id: Optional parent call ID for tracking
            conversation_id: Optional conversation ID
            message_id: Optional message ID
            
        Returns:
            Execute the agent. Always returns an async generator.
            - If stream=True: Yields all reasoning, response, reflection, and refinement chunks.
            - If stream=False: Yields completed blocks for reasoning, initial response,
                            reflection assessment, and final (possibly refined) response.
        """
        # Ensure fully initialized before running
        self._ensure_initialized()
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
                # 1. Prepare original history
                original_history_normalized = self._normalize_history(history or [])
                
                # History for main LLM call starts with original history.
                # This list will be extended by reasoning output if enabled.
                final_history_for_llm.extend(original_history_normalized)

                # 2. Perform Reasoning (if enabled)
                if self.config.enable_reasoning:
                    # Create a copy of the normalized history specifically for the reasoning phase.
                    # This ensures that the reasoning phase doesn't modify the list being built for final_history_for_llm directly,
                    # though in current logic it only reads from it.
                    # This copy is made *only if* reasoning is enabled.
                    history_for_reasoning = original_history_normalized.copy()
                    
                    if stream:
                        reasoning_content_parts = []
                        async for chunk in self._stream_reasoning(
                            message, # Current user message
                            history_for_reasoning, # History up to current message for reasoning
                            agent_run_call_id
                        ):
                            yield chunk 
                            if chunk.get("type") == ChunkType.REASONING_CHUNK:
                                reasoning_content_parts.append(chunk.get("content", ""))
                        if reasoning_content_parts:
                            # Add aggregated reasoning to history for subsequent LLM calls
                            full_reasoning_json_string = ''.join(reasoning_content_parts)
                            final_history_for_llm.append({
                                "role": MessageRole.ASSISTANT.value,
                                "content": full_reasoning_json_string
                            })
                    else: # stream=False, but reasoning is enabled
                        # Perform reasoning internally
                        injected_reasoning_messages = await self._perform_reasoning(
                            message, # Current user message
                            history_for_reasoning, # History up to current message for reasoning
                            agent_run_call_id
                        )
                        # Add reasoning to history for subsequent LLM calls
                        final_history_for_llm.extend(injected_reasoning_messages)
                        
                        # Yield the completed reasoning block(s) as dict(s) for the client
                        # even in non-streaming mode for the main response.
                        for reasoning_msg_dict in injected_reasoning_messages:
                            yield { # Yield completed reasoning block
                                "type": ChunkType.REASONING_BLOCK_COMPLETE.value if hasattr(ChunkType, "REASONING_BLOCK_COMPLETE") else "reasoning_block_complete",
                                "role": reasoning_msg_dict.get("role"),
                                "content": reasoning_msg_dict.get("content"),
                                "agent": self.name, "conversation_id": conversation_id, "message_id": current_message_id,
                            }
                    logger.info(f"Agent '{self.name}': Reasoning phase completed.")
                
                # 3. Setup ConversationManager (main LLM turn)
                convo_manager = Conversation(
                    agent_name=self.name, agent_id=agent_run_call_id, llm_service=self.llm_service,
                    tool_manager=self.tool_manager, system_prompt=self.system_prompt,
                    llm_config=self.llm_config, tool_executor=self.call_tool
                )

                # 4. Execute main conversation and reflection
                if stream:
                    # The call to self._orchestrate_streaming_response() returns an async generator
                    # The async for loop correctly iterates over it.
                    async for chunk in self._orchestrate_streaming_response(
                        convo_manager, message, final_history_for_llm, 
                        conversation_id, current_message_id, agent_run_call_id
                    ):
                        yield chunk
                else: 
                    async for stage_output in self._orchestrate_non_streaming_response(
                        convo_manager, message, final_history_for_llm, 
                        conversation_id, current_message_id, agent_run_call_id
                    ):
                        yield stage_output 
            
            except Exception as e:
                self.call_tracker.end_call(execution_id=agent_run_call_id, error=str(e))
                logger.error(f"Critical error in agent run for '{self.name}': {str(e)}", exc_info=True)
                yield create_error_chunk(
                    error_message=f"An error occurred during agent processing: {str(e)}",
                    error_type=type(e).__name__,
                    conversation_id=conversation_id, message_id=current_message_id,
                )
                if stream: 
                    yield {"type": ChunkType.STREAM_END.value, "role": MessageRole.ASSISTANT.value, "conversation_id": conversation_id, "message_id": current_message_id, "error": str(e)}

    async def _stream_reasoning(
        self,
        message: str,
        history: List[Dict[str, Any]],
        parent_call_id: str
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Stream reasoning process with real-time updates."""
        if not self.config.enable_reasoning:
            return

        reasoning_call_id = self.call_tracker.start_call(
            call_type="reasoning_phase",
            parent_execution_id=parent_call_id,
            agent_name=self.name,
            message=f"Reasoning for: {message[:100]}"
        )
        
        try:
            # Signal reasoning start
            yield {
                "type": ChunkType.REASONING_START.value,
                "role": MessageRole.ASSISTANT.value,
                "agent": self.name,
                "call_id": reasoning_call_id
            }
            
            # Prepare messages for reasoning LLM
            messages = [
                {"role": "system", "content": self.reasoning_prompt_template_with_tools}
            ]
            messages.extend(history)
            messages.append({"role": "user", "content": message})
            
            # Get config
            if not self.reasoning_llm_config:
                raise ValueError(f"Reasoning enabled but no reasoning_llm_config for agent '{self.name}'")
            
            # Stream reasoning
            full_content = []
            async for chunk in self.llm_service.create_stream(
                messages=messages,
                model=self.reasoning_llm_config['model'],
                temperature=self.reasoning_llm_config.get('temperature'),
                response_format={"type": "json_object"}
            ):
                if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                    content = chunk.choices[0].delta.content
                    full_content.append(content)
                    
                    yield {
                        "type": ChunkType.REASONING_CHUNK.value,
                        "role": MessageRole.ASSISTANT.value,
                        "content": content,
                        "agent": self.name
                    }
            
            # Extract thinking content
            full_text = "".join(full_content)
            extracted_thought_json_str = full_text.strip() # This is the full JSON string
            reasoning_summary_for_chunk = "Reasoning complete." # Default summary
            try:
                parsed_reasoning = json.loads(extracted_thought_json_str)
                # Create a more meaningful summary, e.g., from the "thoughts" field
                # or indicate if a plan was generated.
                if "thoughts" in parsed_reasoning and parsed_reasoning["thoughts"]:
                    summary_text = str(parsed_reasoning["thoughts"])
                    reasoning_summary_for_chunk = summary_text[:200] + "..." if len(summary_text) > 200 else summary_text
                elif "plan" in parsed_reasoning and parsed_reasoning["plan"]:
                    reasoning_summary_for_chunk = f"Plan generated with {len(parsed_reasoning['plan'])} steps."

            except json.JSONDecodeError:
                logger.warning(f"Could not parse JSON for reasoning summary in stream for '{self.name}'. Raw: {extracted_thought_json_str[:100]}...")
                reasoning_summary_for_chunk = "Reasoning output generated (unable to parse for summary)."

            yield {
                "type": ChunkType.REASONING_END.value,
                "role": MessageRole.ASSISTANT.value,
                "agent": self.name,
                "reasoning_summary": reasoning_summary_for_chunk, # Use the new summary
                "call_id": reasoning_call_id
            }
            self.call_tracker.end_call(execution_id=reasoning_call_id, result={"reasoning_output_type": "json", "content_length": len(extracted_thought_json_str)})
        except Exception as e:
            logger.error(f"Error during reasoning stream for '{self.name}': {e}", exc_info=True)
            self.call_tracker.end_call(execution_id=reasoning_call_id, error=str(e))
            yield create_error_chunk(
                error_message=f"Reasoning failed: {str(e)}",
                error_type="REASONING_ERROR",
            )

    async def _evaluate_response_for_reflection(
        self,
        original_user_query: str,
        conversation_history: List[Dict[str, Any]],
        current_agent_answer: str,
        parent_agent_run_call_id: Optional[str]
    ) -> Tuple[Optional[ReflectionResponse], bool, Optional[str]]:
        """
        Performs self-reflection on the current agent answer and returns assessment.

        Returns:
            A tuple: (ReflectionResponse object or None, is_adequate (bool), critique_for_refinement (str) or None)
        """
        try:
            reflection_assessment = await self._perform_self_reflection(
                original_user_query=original_user_query,
                conversation_history=conversation_history,
                agent_answer=current_agent_answer,
                parent_agent_run_call_id=parent_agent_run_call_id
            )

            if not reflection_assessment: 
                logger.warning(f"Agent '{self.name}': Self-reflection returned no assessment object. Assuming adequate.")
                return None, True, None 

            is_adequate_flag = reflection_assessment.adequate
            critique_for_refinement = None 
            if not is_adequate_flag:
                critique_for_refinement = reflection_assessment.critique
            
            return reflection_assessment, is_adequate_flag, critique_for_refinement

        except Exception as e_reflect:
            logger.error(f"Agent '{self.name}': Error during reflection assessment call: {e_reflect}", exc_info=True)
            # In case of error during assessment, assume not adequate to be safe.
            # The error string itself becomes the critique.
            return None, False, f"Error during self-reflection assessment: {str(e_reflect)}"

    async def _orchestrate_streaming_response(
        self,
        convo_manager: Conversation,
        message: str, # Original user message for this turn
        history_for_main_llm: List[Dict[str, Any]], # History including reasoning
        conversation_id: str,
        message_id: str,
        agent_run_call_id: str 
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Orchestrates streaming response generation, optionally including reflection."""
        
        collected_content_parts = []
        
        # If Conversation.run(stream=True) returns a coroutine that, when awaited,
        # gives the async generator, we need to await it first.
        event_generator = await convo_manager.run(
            message=message, history=history_for_main_llm,
            conversation_id=conversation_id, message_id=message_id,
            parent_call_id=agent_run_call_id, stream=True
        )
        # Ensure that what event_generator holds is actually an async generator
        if not isinstance(event_generator, AsyncGenerator):
            logger.error(f"ConversationManager.run (stream=True) did not return an AsyncGenerator, got {type(event_generator)}. Streaming will fail.")
            # Yield an error and stop, or raise an exception
            yield create_error_chunk(
                error_message="Internal streaming setup error: ConversationManager did not provide a valid stream.",
                error_type="STREAMING_SETUP_ERROR",
                conversation_id=conversation_id, message_id=message_id
            )
            yield {"type": ChunkType.STREAM_END.value, "role": MessageRole.ASSISTANT.value, "conversation_id": conversation_id, "message_id": message_id, "error": "Streaming setup error"}
            return

        async for chunk in event_generator: 
            yield chunk
            if (chunk.get("type") == ChunkType.CONTENT.value and
                chunk.get("role") == MessageRole.ASSISTANT.value and
                isinstance(chunk.get("content"), str) and
                not chunk.get("tool_call_id") and
                (not chunk.get("execution_context") or
                 chunk.get("execution_context", {}).get('agent_name') == self.name)):
                collected_content_parts.append(chunk["content"])

        # Initialize current_agent_answer with the initially collected content
        current_agent_answer = "".join(collected_content_parts)

        if self.config.enable_self_reflection and current_agent_answer: # Reflect only if there's initial content
            # current_agent_answer is already initialized with the content from convo_manager
            for attempt in range(MAX_REFLECTION_ATTEMPTS):
                yield { 
                    "type": ChunkType.REFLECTION_START.value, "role": MessageRole.ASSISTANT.value,
                    "agent": self.name, "attempt": attempt + 1, "max_attempts": MAX_REFLECTION_ATTEMPTS,
                    "conversation_id": conversation_id, "message_id": message_id,
                }
                
                assessment_obj, is_adequate, critique = await self._evaluate_response_for_reflection(
                    original_user_query=message,
                    conversation_history=history_for_main_llm,
                    current_agent_answer=current_agent_answer,
                    parent_agent_run_call_id=agent_run_call_id
                )

                if assessment_obj:
                    yield {
                        "type": ChunkType.REFLECTION_STEP.value, "role": MessageRole.ASSISTANT.value,
                        "agent": self.name, 
                        "is_adequate": assessment_obj.adequate,
                        "summary": assessment_obj.critique,
                        "conversation_id": conversation_id, "message_id": message_id,
                    }
                elif critique: # Indicates an error from _evaluate_response_for_reflection
                    yield create_error_chunk(error_message=f"Reflection assessment failed: {critique}", error_type="REFLECTION_ASSESSMENT_ERROR", conversation_id=conversation_id, message_id=message_id)
                    yield { "type": ChunkType.REFLECTION_END.value, "role": MessageRole.ASSISTANT.value, "agent": self.name, "status": "error_assessment", "conversation_id": conversation_id, "message_id": message_id, }
                    break 

                if is_adequate:
                    yield { "type": ChunkType.REFLECTION_END.value, "role": MessageRole.ASSISTANT.value, "agent": self.name, "status": "approved", "conversation_id": conversation_id, "message_id": message_id, }
                    break 
                else:
                    if not critique: 
                        logger.warning(f"Agent '{self.name}': Response not adequate but no critique found. Skipping refinement.")
                        yield { "type": ChunkType.REFLECTION_END.value, "role": MessageRole.ASSISTANT.value, "agent": self.name, "status": "skipped_no_critique", "conversation_id": conversation_id, "message_id": message_id, }
                        break
                        
                    refined_answer_parts = []
                    async for refined_chunk in self._stream_refinement(
                        original_answer=current_agent_answer,
                        critique=critique, 
                        parent_call_id=agent_run_call_id
                    ):
                        yield refined_chunk 
                        if refined_chunk.get("type") == ChunkType.CONTENT.value and refined_chunk.get("is_refinement"):
                            refined_answer_parts.append(str(refined_chunk.get("content","")))
                    if refined_answer_parts:
                        current_agent_answer = "".join(refined_answer_parts)
                
                if attempt == MAX_REFLECTION_ATTEMPTS - 1 and not is_adequate: # Check adequacy from the helper
                    logger.warning(f"Agent '{self.name}': Reflection reached max attempts without an adequate response.")
                    yield { "type": ChunkType.REFLECTION_END.value, "role": MessageRole.ASSISTANT.value, "agent": self.name, "status": "max_attempts_reached", "conversation_id": conversation_id, "message_id": message_id, }
        
        # Log the final state of current_agent_answer after all processing in this handler.
        # current_agent_answer is now guaranteed to be defined (as empty string if no content was ever generated).
        if current_agent_answer: 
            logger.info(
                f"Agent '{self.name}' final content for stream after reflection/refinement (call_id: {agent_run_call_id}): '{current_agent_answer[:150]}{'...' if len(current_agent_answer) > 150 else ''}'",
                extra={
                    "conversation_id": conversation_id, 
                    "message_id": message_id,
                    "agent_run_call_id": agent_run_call_id,
                    "full_content_length": len(current_agent_answer)
                }
            )
            # Yield the definitive final response text
            yield {
                "type": ChunkType.FINAL_AGENT_RESPONSE_TEXT.value,
                "role": MessageRole.ASSISTANT.value,
                "content": current_agent_answer,
                "agent": self.name,
                "conversation_id": conversation_id, 
                "message_id": message_id, 
            }
        elif not collected_content_parts:
             logger.info(
                f"Agent '{self.name}' stream processing ended without generating primary text content (call_id: {agent_run_call_id}).",
                extra={ "conversation_id": conversation_id, "message_id": message_id, "agent_run_call_id": agent_run_call_id }
            )

    async def _orchestrate_non_streaming_response(
        self,
        convo_manager: Conversation,
        message: str,
        history: List[Dict[str, Any]],
        conversation_id: str,
        message_id: str,
        agent_run_call_id: str 
    ) -> AsyncGenerator[Union[Dict[str, Any], AgentResponse], None]:
        """
        Orchestrates non-streaming response generation, optionally including reflection.
        Yields:
        1. Initial AgentResponse (from ConversationManager).
        2. ReflectionResponse dict (if reflection enabled and occurs).
        3. Final AgentResponse (potentially updated by refinement).
        """
        initial_agent_response = await convo_manager.run(
            message=message, history=history,
            conversation_id=conversation_id, message_id=message_id,
            parent_call_id=agent_run_call_id, stream=False
        )
        yield initial_agent_response 

        if self.config.enable_self_reflection and initial_agent_response.content:
            current_agent_answer_content = initial_agent_response.content
            final_agent_response_to_yield = initial_agent_response

            for attempt in range(MAX_REFLECTION_ATTEMPTS):
                assessment_obj, is_adequate, critique = await self._evaluate_response_for_reflection(
                    original_user_query=message,
                    conversation_history=history,
                    current_agent_answer=current_agent_answer_content,
                    parent_agent_run_call_id=agent_run_call_id
                )

                if assessment_obj:
                    yield {
                        "type": ChunkType.REFLECTION_ASSESSMENT_COMPLETE.value if hasattr(ChunkType, "REFLECTION_ASSESSMENT_COMPLETE") else "reflection_assessment_complete",
                        "assessment": assessment_obj.model_dump(),
                        "agent": self.name, "conversation_id": conversation_id, "message_id": message_id,
                    }
                elif critique: 
                    yield create_error_chunk(error_message=f"Reflection assessment failed: {critique}", error_type="REFLECTION_NON_STREAM_ERROR", conversation_id=conversation_id, message_id=message_id)
                    break 

                if is_adequate:
                    break 
                else: 
                    if not critique:
                        logger.warning(f"Agent '{self.name}' (non-stream): Response not adequate but no critique. Using current.")
                        break
                        
                    logger.info(f"Agent '{self.name}' (non-stream): Refining answer (attempt {attempt+1}). Critique: {critique[:100]}...")
                    refined_content = await self._non_stream_refinement(
                        original_answer=current_agent_answer_content, critique=critique, parent_call_id=agent_run_call_id
                    )
                    current_agent_answer_content = refined_content 
                    final_agent_response_to_yield = AgentResponse(
                        content=current_agent_answer_content,
                        message_id=message_id, 
                        conversation_id=conversation_id,
                        tool_results=initial_agent_response.tool_results, 
                        error=None, error_type=None
                    )

                if attempt == MAX_REFLECTION_ATTEMPTS - 1:
                    logger.warning(f"Agent '{self.name}' (non-stream): Reflection reached max attempts.")
            
            yield final_agent_response_to_yield

    async def _stream_refinement(
        self,
        original_answer: str,
        critique: str,
        parent_call_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Stream a refined answer based on critique."""
        messages = self._prepare_refinement_messages(original_answer, critique)
        
        if not self.llm_config:
            raise ValueError(f"No llm_config available for agent '{self.name}' for refinement.")

        refinement_call_id = self.call_tracker.start_call(
            call_type="refinement_phase",
            parent_execution_id=parent_call_id,
            agent_name=self.name,
            message=f"Refining answer based on critique: {critique[:100]}"
        )
        try:
            yield { "type": ChunkType.CONTENT_REFINEMENT_START.value if hasattr(ChunkType, 'CONTENT_REFINEMENT_START') else "content_refinement_start", "role": MessageRole.ASSISTANT.value, "call_id": refinement_call_id }

            async for chunk in self.llm_service.create_stream(
                messages=messages,
                model=self.llm_config['model'],
                temperature=self.llm_config.get('temperature')
            ):
                if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                    yield {
                        "type": ChunkType.CONTENT.value,
                        "role": MessageRole.ASSISTANT.value,
                        "content": chunk.choices[0].delta.content,
                        "is_refinement": True
                    }
            self.call_tracker.end_call(execution_id=refinement_call_id, result="completed")
            yield { "type": ChunkType.CONTENT_REFINEMENT_END.value if hasattr(ChunkType, 'CONTENT_REFINEMENT_END') else "content_refinement_end", "role": MessageRole.ASSISTANT.value, "call_id": refinement_call_id }
        except Exception as e:
            logger.error(f"Error during stream refinement for agent '{self.name}': {e}", exc_info=True)
            self.call_tracker.end_call(execution_id=refinement_call_id, error=str(e))
            yield create_error_chunk(error_message=f"Refinement streaming failed: {e}", error_type="REFINEMENT_STREAM_ERROR")

    async def _non_stream_refinement(
        self,
        original_answer: str,
        critique: str,
        parent_call_id: Optional[str] = None
    ) -> str:
        """Generate a refined answer based on critique (non-streaming)."""
        messages = self._prepare_refinement_messages(original_answer, critique)
        
        if not self.llm_config:
            raise ValueError(f"No llm_config available for agent '{self.name}' for refinement.")

        refinement_call_id = self.call_tracker.start_call(
            call_type="refinement_phase",
            parent_execution_id=parent_call_id,
            agent_name=self.name,
            message=f"Refining answer based on critique: {critique[:100]}"
        )
        try:
            completion = await self.llm_service.create_completion(
                messages=messages,
                model=self.llm_config['model'],
                temperature=self.llm_config.get('temperature')
            )
            if completion.choices and completion.choices[0].message and completion.choices[0].message.content:
                refined_text = completion.choices[0].message.content.strip()
                self.call_tracker.end_call(execution_id=refinement_call_id, result={"refined_content_length": len(refined_text)})
                return refined_text
            else:
                error_msg = "Refinement LLM call returned no content."
                logger.error(f"Agent '{self.name}': {error_msg}")
                self.call_tracker.end_call(execution_id=refinement_call_id, error=error_msg)
                return f"{original_answer}\n[Note: Refinement failed to produce content. Critique: {critique}]"
        except Exception as e:
            logger.error(f"Error during non-stream refinement for agent '{self.name}': {e}", exc_info=True)
            self.call_tracker.end_call(execution_id=refinement_call_id, error=str(e))
            raise

    def _prepare_refinement_messages(self, original_answer: str, critique: str) -> List[Dict[str, str]]:
        """Prepare messages for refinement LLM call."""
        return [
            {
                "role": MessageRole.USER.value,
                "content": DEFAULT_REFINEMENT_PROMPT.format(
                    original_answer=original_answer,
                    critique=critique
                )
            }
        ]

    async def _perform_reasoning(
        self,
        current_message_text: str,
        history_for_reasoning: list[dict],
        parent_agent_run_call_id: Optional[str] = None
    ) -> list[dict]:
        """
        Performs native text reasoning.
        Returns a list of message dictionaries (usually one) to be injected into history.
        """
        if not self.config.enable_reasoning:
            return []

        # No fallbacks - config must exist
        if not self.reasoning_llm_config:
            raise ValueError(
                f"Reasoning is enabled for agent '{self.name}' but no reasoning_llm_config found."
            )
        reasoning_llm_service = self._get_reasoning_llm_service()
        injected_messages = []
        reasoning_call_id = self.call_tracker.start_call(
            call_type="reasoning_phase", 
            parent_execution_id=parent_agent_run_call_id,
            agent_name=self.name,
            message=f"Reasoning for: {current_message_text[:100]}"
        )
        
        with logger.with_context(call_id=reasoning_call_id, agent=self.name):
            try:
                logger.info(f"Performing reasoning for agent '{self.name}'.")
                
                messages_for_llm = [
                    {"role": "system", "content": self.reasoning_prompt_template_with_tools}
                ]
                messages_for_llm.extend(history_for_reasoning)
                messages_for_llm.append({"role": "user", "content": current_message_text})

                completion = await reasoning_llm_service.create_completion(
                    messages=messages_for_llm,
                    model=self.reasoning_llm_config['model'],
                    temperature=self.reasoning_llm_config.get('temperature'),
                    response_format={"type": "json_object"}
                )

                if completion.choices and completion.choices[0].message and completion.choices[0].message.content:
                    reasoning_text_raw = completion.choices[0].message.content.strip()
                    
                    # Extract thinking content
                    try:
                        parsed_reasoning = json.loads(reasoning_text_raw)
                        # Option 1: Store the raw JSON string
                        # content_for_history = reasoning_text_raw
                        
                        # Option 2: Store a pretty-printed version for readability if desired
                        # content_for_history = json.dumps(parsed_reasoning, indent=2)

                        # Option 3: Create a custom string representation (more complex)
                        # For simplicity, let's assume storing the raw JSON string or pretty-printed.
                        # We'll use the raw JSON string here.
                        content_for_history = reasoning_text_raw

                        if content_for_history: # Ensure there's something to add
                            reasoning_message_dict = {
                                "role": MessageRole.ASSISTANT.value,
                                "content": content_for_history, # Store the JSON string directly
                            }
                            injected_messages.append(reasoning_message_dict)
                            logger.info(f"Reasoning produced JSON content for '{self.name}'.")
                        else:
                            logger.warning(f"Reasoning for '{self.name}' resulted in empty content after parsing.")

                    except json.JSONDecodeError as e:
                        logger.error(f"Failed to parse reasoning JSON for '{self.name}': {e}. Raw: {reasoning_text_raw}")
                        # Decide how to handle: add raw string? add error message? For now, let's add the raw string
                        # so it's not lost, but log the error.
                        reasoning_message_dict = {
                            "role": MessageRole.ASSISTANT.value,
                            "content": f"[Unparseable Reasoning Output: {reasoning_text_raw}]",
                        }
                        injected_messages.append(reasoning_message_dict)

                self.call_tracker.end_call(
                    execution_id=reasoning_call_id, 
                    result={"type": "native_text", "injected_message_count": len(injected_messages)}
                )
                return injected_messages
                
            except Exception as e:
                logger.error(f"Error during reasoning phase for '{self.name}': {e}", exc_info=True)
                self.call_tracker.end_call(execution_id=reasoning_call_id, error=str(e))
                raise

    async def _perform_self_reflection(
        self,
        original_user_query: str,
        conversation_history: List[Dict[str, Any]],
        agent_answer: str,
        parent_agent_run_call_id: Optional[str] = None
    ) -> Optional[ReflectionResponse]:
        """
        Performs a self-reflection step on the agent's proposed answer.
        
        Returns:
            A ReflectionResponse object if successful, None if reflection is disabled.
        
        Raises:
            ValueError: If reflection is enabled but config is missing
            ValidationError: If reflection response doesn't match expected format
        """
        if not self.config.enable_self_reflection:
            logger.debug(f"Agent '{self.name}': Self-reflection is disabled. Skipping.")
            return None
        if not self.reflection_llm_config:
            raise ValueError(
                f"Self-reflection is enabled for agent '{self.name}' but no reflection_llm_config found."
            )
        reflection_llm_service = self._get_reflection_llm_service()
        
        # Prepare history text for the prompt
        history_text_parts = []
        for msg in conversation_history:
            role = msg.get("role", "unknown").capitalize()
            content = msg.get("content", "")
            if msg.get("tool_calls"):
                content += f"\nTool Calls: {json.dumps(msg.get('tool_calls'))}"
            history_text_parts.append(f"{role}: {content}")
        conversation_history_text = "\n".join(history_text_parts)

        # Use the imported prompt template
        formatted_reflection_prompt = self.reflection_prompt_template.format(
            original_user_query=original_user_query,
            conversation_history_text=conversation_history_text,
            agent_answer=agent_answer
        )

        reflection_messages = [
            {"role": "user", "content": formatted_reflection_prompt}
        ]
        
        reflection_call_id = self.call_tracker.start_call(
            call_type="self_reflection_phase",
            parent_execution_id=parent_agent_run_call_id,
            agent_name=self.name,
            message=f"Self-reflecting on answer to: {original_user_query[:100]}"
        )

        with logger.with_context(call_id=reflection_call_id, agent=self.name):
            try:
                logger.info(f"Agent '{self.name}': Performing self-reflection on its answer.")
                
                completion = await reflection_llm_service.create_completion(
                    messages=reflection_messages,
                    model=self.reflection_llm_config['model'],
                    temperature=self.reflection_llm_config.get('temperature'),
                    response_format={"type": "json_object"}
                )

                if completion.choices and completion.choices[0].message and completion.choices[0].message.content:
                    reflection_json_str = completion.choices[0].message.content.strip()
                    
                    # Clean up potential markdown ```json ... ``` block
                    if reflection_json_str.startswith("```json"):
                        reflection_json_str = reflection_json_str[7:]
                    if reflection_json_str.endswith("```"):
                        reflection_json_str = reflection_json_str[:-3]
                    reflection_json_str = reflection_json_str.strip()
                    
                    parsed_reflection = json.loads(reflection_json_str)
                    reflection_response = ReflectionResponse(**parsed_reflection)
                    
                    self.call_tracker.end_call(
                        execution_id=reflection_call_id, 
                        result=reflection_response.model_dump()
                    )

                    # Prepare data for structured logging
                    log_data = {
                        "is_adequate": reflection_response.adequate,
                        "critique": reflection_response.critique,
                    }
                    
                    logger.info(
                        f"Agent '{self.name}': Self-reflection successful. Adequate: {reflection_response.adequate}",
                        data=log_data
                    )
                    return reflection_response
                else:
                    error_msg = "Self-reflection LLM call returned no content"
                    logger.error(f"Agent '{self.name}': {error_msg}")
                    self.call_tracker.end_call(
                        execution_id=reflection_call_id,
                        error=error_msg
                    )
                    raise ValueError(error_msg)

            except (json.JSONDecodeError, ValidationError) as e:
                logger.error(
                    f"Agent '{self.name}': Failed to parse self-reflection response: {e}. Raw: {reflection_json_str if 'reflection_json_str' in locals() else 'N/A'}",
                    exc_info=True
                )
                self.call_tracker.end_call(
                    execution_id=reflection_call_id,
                    error=str(e)
                )
                raise
            except Exception as e:
                logger.error(
                    f"Agent '{self.name}': Error during self-reflection phase: {e}",
                    exc_info=True
                )
                self.call_tracker.end_call(execution_id=reflection_call_id, error=str(e))
                raise

    def _normalize_history_item(self, item: Union[dict, HistoryMessage]) -> Optional[Dict[str, Any]]:
        """Normalize a single history item to dict format."""
        if isinstance(item, dict):
            return item
        elif hasattr(item, 'model_dump'):
            return item.model_dump(mode='json', exclude_none=True)
        else:
            logger.warning(f"Skipping unknown history item type: {type(item)} in agent '{self.name}'")
            return None

    def _normalize_history(self, history: List[Union[dict, HistoryMessage]]) -> List[Dict[str, Any]]:
        """Normalize history to list of dicts, filtering out None items."""
        normalized_history = []
        for item in history:
            normalized_item = self._normalize_history_item(item)
            if normalized_item is not None:
                normalized_history.append(normalized_item)
        return normalized_history

    def _get_reasoning_llm_service(self) -> LLMService:
        """Returns the LLM service instance for reasoning.
        The actual configuration (model, temp) is passed at call time."""
        return self.llm_service

    def _get_reflection_llm_service(self) -> LLMService:
        """Returns the LLM service instance for reflection.
        The actual configuration (model, temp) is passed at call time."""
        return self.llm_service

    @property
    def has_reasoning(self) -> bool:
        """Check if reasoning is enabled for this agent."""
        return self.config.enable_reasoning and self.config.reasoning_config is not None

    @property
    def has_reflection(self) -> bool:
        """Check if self-reflection is enabled for this agent."""
        return self.config.enable_self_reflection and self.config.reflection_config is not None

    def __repr__(self) -> str:
        """String representation of the agent."""
        return (f"<{self.__class__.__name__}(name='{self.name}', "
                f"tools={len(self.tool_manager.list_tools()) if self._initialized else 'uninitialized'}, "
                f"reasoning={self.has_reasoning if self._initialized else 'uninitialized'}, "
                f"reflection={self.has_reflection if self._initialized else 'uninitialized'})>")

    def _get_llm_service(self, purpose: str) -> LLMService:
        """
        Generic getter for LLM service, mainly for internal consistency.
        Specific services for reasoning/reflection are resolved via their dedicated methods.
        """
        logger.debug(f"LLM service requested for purpose: {purpose} in agent {self.name}. Returning main service.")
        return self.llm_service
        
    @cached_property
    def reasoning_llm_config(self) -> Optional[Dict[str, Any]]:
        """Get reasoning LLM config if reasoning is enabled."""
        if self.config.enable_reasoning:
            if not self.config.reasoning_config or not self.config.reasoning_config.llm_config:
                raise ValueError(f"Reasoning enabled for agent '{self.name}' but reasoning_config.llm_config is missing.")
            return self.config.reasoning_config.llm_config
        return None
    
    @cached_property
    def reflection_llm_config(self) -> Optional[Dict[str, Any]]:
        """Get reflection LLM config if reflection is enabled."""
        if self.config.enable_self_reflection:
            if not self.config.reflection_config or not self.config.reflection_config.llm_config:
                raise ValueError(f"Reflection enabled for agent '{self.name}' but reflection_config.llm_config is missing.")
            return self.config.reflection_config.llm_config
        return None
    
    @cached_property
    def reasoning_prompt_template(self) -> str:
        """
        Get the reasoning prompt template.
        This will always return DEFAULT_NATIVE_REASONING_PROMPT as custom templates are not supported.
        Raises error if reasoning is not configured.
        """
        if not self.config.enable_reasoning:
            raise RuntimeError(f"Attempted to get reasoning_prompt_template, but reasoning is not enabled for agent '{self.name}'.")
        if not self.config.reasoning_config: # This check is still good to ensure reasoning_config itself exists
            raise ValueError(f"Reasoning enabled for agent '{self.name}' but the reasoning_config object (which holds LLM settings for reasoning) is missing.")
        
        # Always use the default native reasoning prompt.
        return DEFAULT_NATIVE_REASONING_PROMPT
    
    @cached_property
    def reflection_prompt_template(self) -> str:
        """Get reflection prompt template. Raises error if reflection not configured."""
        if not self.config.enable_self_reflection:
            raise RuntimeError(f"Attempted to get reflection_prompt_template, but reflection is not enabled for agent '{self.name}'.")
        if not self.config.reflection_config:
            raise ValueError(f"Reflection enabled for agent '{self.name}' but reflection_config is missing.")
            
        template = self.config.reflection_config.prompt_template
        if template:
            return template
        return DEFAULT_SELF_REFLECTION_PROMPT

    @cached_property
    def reasoning_prompt_template_with_tools(self) -> str:
        """
        Get the reasoning prompt template and append available tool information.
        Raises error if reasoning is not configured or enabled.
        """
        if not self.config.enable_reasoning:
            raise RuntimeError(
                f"Attempted to get reasoning_prompt_template_with_tools, "
                f"but reasoning is not enabled for agent '{self.name}'."
            )
        
        base_template = self.reasoning_prompt_template

        # Get formatted tool descriptions for the current agent
        formatted_tools = ""
        if self.tool_manager and hasattr(self.tool_manager, 'list_tools'):
            tools_list = self.tool_manager.list_tools(format="openai")
            if tools_list:
                formatted_tools = format_tools_section(tools_list, detailed=True)
        
        if formatted_tools:
            # Append tool information. Ensure a clear separation.
            # The DEFAULT_NATIVE_REASONING_PROMPT guides *how* to think.
            # The tools are *what* it can think about using.
            # The <tooling> tags from format_tools_section provide structure.
            return f"{base_template}\n\n{formatted_tools}"
        else:
            return base_template