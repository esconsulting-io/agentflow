from typing import Dict, List, Any, Optional, Callable, Type, AsyncGenerator, Union, Tuple, TypedDict
from collections.abc import AsyncGenerator as AsyncGeneratorABC # Import for type checking
from openai import AsyncOpenAI 
from openai.types.chat import ChatCompletionMessage, ChatCompletionMessageToolCall
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, ChoiceDeltaToolCall
import os
import traceback
from datetime import datetime
import json
import uuid
import asyncio
from asyncio import Queue # Step 2: Import Queue

# Framework imports
from .enhanced_logger import get_logger, LogEventType, conversation_id_var, message_id_var, call_id_var
from .base_tool import BaseTool
from error_handling import ToolError
from .openai_utils import (
    convert_to_openai_messages,
    create_error_chunk,
)
from .llm_service import LLMService
from .registry import agent_registry
from prompts import get_system_prompt
from .request_tracer import get_tracer, tracer
from .decorators import RetryStrategy
from .call_tracker import CallTracker
from .models import ToolResponse, AgentResponse
from .utils.serialization import serialize_tool_result
from .tool_manager import ToolManager
from .conversation_manager import ConversationManager

# Get the enhanced logger
logger = get_logger()

# Constants
MAX_DEPTH = 5

# Define the structure for pending tool call data
class PendingToolCallData(TypedDict):
    name: Optional[str]
    args_chunks: List[str]
    is_name_complete: bool

class BaseAgent:
    """
    Base class for modular agents, managing tools via ToolManager
    and handling execution logic.
    """
    def __init__(
        self,
        name: str,
        llm_service: LLMService,
        system_prompt: Optional[str] = None,
        llm_config: Optional[Dict[str, Any]] = None, # e.g., {"model": "gpt-4o-mini", "temperature": 0.7}
        examples: Optional[List[Dict[str, Any]]] = None,
    ):
        self.name = name
        self.description = ""
        self.history = []
        self.stream_depth = 0  # Track nesting level for streaming
        
        # Log agent initialization
        logger.info(f"Initializing agent: {name}", 
                   event=LogEventType.SYSTEM_INFO,
                   agent=name)
        
        default_llm_config = {"model": "gpt-4o-mini", "temperature": 0.7}
        self.llm_config = llm_config or default_llm_config
        if "model" not in self.llm_config:
             logger.warning(f"Agent '{self.name}' llm_config missing 'model'. Defaulting to gpt-4o-mini.")
             self.llm_config["model"] = "gpt-4o-mini"
        
        # Store the provided LLM service instance
        if not isinstance(llm_service, LLMService):
            raise TypeError("llm_service must implement the LLMService protocol (create_completion, create_stream methods).")
        self.llm_service = llm_service
        
        # Set the system prompt using provided value or generate one
        self.system_prompt = system_prompt or get_system_prompt(
            agent_type=self.name,
            # Will use available tools once they're registered
            examples=examples
        )
        
        # Instantiate ToolManager
        self.tool_manager = ToolManager(agent_name=self.name)
        
        # Track active tool calls initiated *by this agent instance*
        self._active_tool_call_tasks: Dict[str, asyncio.Task] = {}
        logger.info(f"Initialized BaseAgent: {self.name} using model {self.llm_config.get('model')} via {type(llm_service).__name__}")

        self.call_tracker = CallTracker()
        logger.info(
            "Agent initialized",
            event=LogEventType.SYSTEM_INFO,
            agent=self.name,
            data={
                "llm_config": self.llm_config,
                "system_prompt_length": len(self.system_prompt) if self.system_prompt else 0,
                "examples_count": len(examples) if examples else 0,
            }
        )

    # --- Tool Management (Delegated) ---
    def register_tool(self, *args, **kwargs) -> BaseTool:
        """Registers a tool by delegating to the ToolManager."""
        # No need to log here, ToolManager logs it
        return self.tool_manager.register_tool(*args, **kwargs)

    def list_tools(self, format: str = 'openai') -> List[Any]:
        """Lists available tools by delegating to the ToolManager."""
        return self.tool_manager.list_tools(format=format)

    async def call_tool(
        self,
        tool_name: str,
        tool_call_id: Optional[str] = None,
        stream: bool = False,
        **kwargs: Any
    ) -> Tuple[Any, Optional[str], Optional[str]]:
        """
        Call a tool, track interaction, and return result, execution ID, and callable type.
        """
        conversation_id = kwargs.pop('conversation_id', None)
        tool_instance = self.tool_manager.get_tool(tool_name)
        callable_type = None # Default

        if not tool_instance:
            logger.error(f"Agent '{self.name}' attempted to call unknown tool '{tool_name}'")
            error_response = ToolResponse(
                name=tool_name,
                result=None,
                call_id=None, 
                parent_call_id=tool_call_id, # Pass original LLM tool call ID if available
                error=f"Tool '{tool_name}' is not registered with agent '{self.name}'.",
                error_type="UNKNOWN_TOOL",
                conversation_id=conversation_id
            )
            return error_response, None, None # Return None for type
        
        # Determine callable type
        is_sub_agent = hasattr(tool_instance.func, '_is_sub_agent_wrapper') and getattr(tool_instance.func, '_is_sub_agent_wrapper', False)
        if is_sub_agent:
            callable_type = 'sub_agent'
        elif hasattr(tool_instance.func, '__tool_metadata__') and getattr(getattr(tool_instance.func, '__tool_metadata__', {}), 'callable_type', None):
             # Check for explicit type from decorator if added later
             callable_type = getattr(tool_instance.func.__tool_metadata__, 'callable_type')
        else:
            callable_type = 'tool' # Default to 'tool' if not sub-agent

        call_id = self.call_tracker.start_call( # Add callable_type to tracking? (Optional)
            call_type=callable_type, # Use determined type here
            parent_id=tool_call_id,
            agent_name=self.name,
            tool_name=tool_name
        )

        with logger.with_context(call_id=call_id, agent=self.name, tool=tool_name):
            tracer.log( # Log the type
                LogEventType.TOOL_START if callable_type == 'tool' else LogEventType.AGENT_CALL_START,
                {"tool_name": tool_name, "arguments": kwargs, "is_sub_agent": is_sub_agent, "callable_type": callable_type, "requested_stream": stream}, # Added callable_type
                agent=self.name, tool=tool_name
            )
            try:
                # Add conversation_id and the LLM's tool_call_id back to kwargs before calling the tool/wrapper
                # The wrapper needs the LLM's tool_call_id to pass as parent_call_id to the sub-agent's run
                if conversation_id is not None:
                    kwargs['conversation_id'] = conversation_id
                if tool_call_id is not None:
                     # Pass the LLM tool call ID for the wrapper to use as parent_call_id for sub-agent's run
                     kwargs['tool_call_id'] = tool_call_id 

                # Pass the stream preference if it's a sub-agent
                if is_sub_agent:
                    kwargs['stream'] = stream 

                # Call the tool/wrapper's func directly via BaseTool's __call__
                result = await tool_instance(**kwargs)

                # --- Handling the result ---
                if is_sub_agent and isinstance(result, AsyncGeneratorABC):
                    # If it's a streaming sub-agent, return the generator directly
                    tracer.log(
                        LogEventType.AGENT_CALL_START,
                        {"tool_name": tool_name, "status": "streaming"},
                        agent=self.name,
                        tool=tool_name
                    )
                    # Return generator AND the execution call_id
                    return result, call_id, callable_type
                else:
                    # For regular tools or non-streaming sub-agents, or errors returned directly
                    
                    # Check if the result itself indicates an error (e.g., dict from sync sub-agent error)
                    error_details = None
                    actual_result = result
                    if isinstance(result, dict) and "error" in result:
                        error_details = result
                        actual_result = None # Don't put the error dict in the result field

                tool_response = ToolResponse(
                    name=tool_name,
                        result=actual_result, 
                        call_id=call_id, # The call_id generated by call_tracker for this specific execution
                        parent_call_id=tool_call_id, # The original LLM tool_call_id that requested this
                        conversation_id=conversation_id,
                        error=error_details.get("error") if error_details else None,
                        error_type=error_details.get("error_type") if error_details else None
                    )
                    
                # End tracking the tool call immediately for non-streaming results/errors
                self.call_tracker.end_call(
                    call_id=call_id,
                        result=tool_response if not error_details else None, 
                        error=tool_response.error
                    )
                    
                log_event = LogEventType.TOOL_END if callable_type == 'tool' else LogEventType.AGENT_CALL_END
                log_data = {"tool_name": tool_name}
                if tool_response.error:
                    log_event = LogEventType.TOOL_ERROR if callable_type == 'tool' else LogEventType.AGENT_ERROR
                    log_data["error"] = tool_response.error
                else:
                    # Ensure result is not None before stringifying
                    res_str = str(tool_response.result) if tool_response.result is not None else "None"
                    log_data["result"] = res_str[:200] + ("..." if len(res_str) > 200 else "")

                tracer.log(log_event, log_data, agent=self.name, tool=tool_name)
                # Return response AND the execution call_id
                return tool_response, call_id, callable_type

            except Exception as e:
                 # This catches exceptions raised during tool_instance(**kwargs) call
                error_response = ToolResponse(
                    name=tool_name,
                    result=None,
                    call_id=call_id, # The call_id for this specific execution attempt
                    parent_call_id=tool_call_id, # The original LLM tool_call_id
                    error=str(e),
                    error_type=type(e).__name__,
                    conversation_id=conversation_id
                )
                # Ensure call tracking ends on exception
                self.call_tracker.end_call(call_id=call_id, error=str(e))

                log_event = LogEventType.TOOL_ERROR if callable_type == 'tool' else LogEventType.AGENT_ERROR
                tracer.log(
                    log_event,
                    {"tool_name": tool_name, "error": str(e)},
                    agent=self.name,
                    tool=tool_name
                )
                logger.error(f"Error calling tool/sub-agent '{tool_name}': {e}", exc_info=True)
                # Return error response AND the execution call_id
                return error_response, call_id, callable_type

    # --- Core Agent Logic --- 
    
    async def call_agent(
        self,
        agent_name: str,
        message: str,
        history: Optional[List[Dict]] = None,
        stream: bool = True,
        parent_call_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> Union[AgentResponse, AsyncGenerator[Dict[str, Any], None]]:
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
                data={"target_agent": agent_name}
            )
            raise ValueError(error_msg)
            
        # Start tracking the agent call
        call_id = self.call_tracker.start_call(
            call_type="agent",
            parent_id=parent_call_id,
            agent_name=agent_name, # This is the target agent
            message=message
        )

        # Set context for logs related to *this specific call* to another agent
        with logger.with_context(call_id=call_id, agent=self.name): # Context agent is the *caller* (self.name)
            try:
                logger.info(
                    f"Calling agent '{agent_name}'",
                    event=LogEventType.AGENT_CALL_START,
                    data={
                        "target_agent": agent_name,
                        "message": message,
                    }
                )

                # Call the target agent's run method
                response = await agent.run(
                    message=message,
                    history=history,
                    stream=stream,
                    parent_call_id=call_id, 
                    conversation_id=conversation_id 
                )

                # End tracking *this* agent call
                self.call_tracker.end_call(
                    call_id=call_id,
                    result=response # Might be large or a generator
                )

                logger.info(
                    f"Agent call to '{agent_name}' completed",
                    event=LogEventType.AGENT_CALL_END,
                    data={
                        "target_agent": agent_name,
                    }
                )

                return response

            except Exception as e:
                # End tracking *this* agent call with error
                self.call_tracker.end_call(
                    call_id=call_id,
                    error=str(e)
                )

                logger.error(
                    f"Error calling agent {agent_name}: {str(e)}",
                    event=LogEventType.AGENT_ERROR,
                    data={
                        "target_agent": agent_name,
                        "error": str(e),
                    },
                    exc_info=True
                )

                # Create an AgentResponse with error information (imported at top)
                error_response = AgentResponse(
                    content=f"Error calling agent {agent_name}: {str(e)}",
                    error=str(e),
                    error_type=type(e).__name__,
                    conversation_id=conversation_id # Pass back conversation_id
                )

                return error_response

    async def run(
        self,
        message: str,
        history: Optional[List[Dict]] = None,
        stream: bool = True,
        parent_call_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> Union[AgentResponse, AsyncGenerator[Dict[str, Any], None]]:
        """
        Run the agent by delegating to the ConversationManager.
        """
        current_message_id = message_id or str(uuid.uuid4())
        call_id = self.call_tracker.start_call(
            call_type="agent_run",
            parent_id=parent_call_id,
            agent_name=self.name,
            message=message
        )
        
        with logger.with_context(
            conversation_id=conversation_id,
            message_id=current_message_id,
            call_id=call_id,
            agent=self.name,
        ):
            log_context_ids = {
                "conversation_id": conversation_id,
                "message_id": current_message_id,
                "call_id": call_id,
                "agent": self.name
            }
            try:
                messages = convert_to_openai_messages(history) if history else []
                messages.insert(0, {"role": "system", "content": self.system_prompt})
                messages.append({"role": "user", "content": message})

                convo_manager = ConversationManager(agent=self)

                if stream:
                    response_gen = convo_manager.run_streaming(
                        messages=messages,
                        log_context_ids=log_context_ids,
                        conversation_id=conversation_id
                    )
                    return response_gen
                else:
                    agent_response: AgentResponse = await convo_manager.run_non_streaming(
                        messages=messages,
                        log_context_ids=log_context_ids,
                        conversation_id=conversation_id
                    )
                    self.call_tracker.end_call(call_id=call_id, result=agent_response)
                    logger.info(
                        "Agent run completion event (non-streaming)",
                        event=LogEventType.AGENT_END,
                        data=agent_response.model_dump(exclude={'tool_results': {'__all__': {'result'}}})
                    )
                    return agent_response

            except Exception as e:
                self.call_tracker.end_call(
                    call_id=call_id,
                    error=str(e)
                )
                
                logger.error(
                    f"Error in agent run: {str(e)}",
                    event=LogEventType.AGENT_ERROR,
                    data={
                        "error": str(e),
                    },
                    exc_info=True
                )
                
                error_response = AgentResponse(
                    content=f"Error in agent run: {str(e)}",
                    error=str(e),
                    error_type=type(e).__name__,
                    conversation_id=conversation_id,
                    message_id=current_message_id
                )
                
                return error_response

    # --- Tool Cancellation ---
    async def cancel_tool_call_task(self, tool_call_id: str) -> bool:
        """Attempt to cancel an ongoing tool call task initiated by this agent.
        NOTE: This implementation is basic and might not work reliably with the
              new concurrent streaming structure without further refinement of task tracking.
        """
        task = self._active_tool_call_tasks.pop(tool_call_id, None)
        if task and not task.done():
            try:
                task.cancel()
                await task # Allow cancellation to propagate
                logger.info(f"Agent '{self.name}' cancelled tool call {tool_call_id}")
                return True
            except asyncio.CancelledError:
                logger.info(f"Tool call {tool_call_id} cancellation confirmed for agent '{self.name}'.")
                return True
            except Exception as e:
                logger.error(f"Error during cancellation of tool call {tool_call_id} for agent '{self.name}': {e}")
                return False
        elif task:
            logger.warning(f"Agent '{self.name}' attempted to cancel tool call {tool_call_id} which was already done.")
            return False
        else:
            logger.warning(f"Agent '{self.name}' attempted to cancel unknown or already completed tool call ID: {tool_call_id}")
            return False
