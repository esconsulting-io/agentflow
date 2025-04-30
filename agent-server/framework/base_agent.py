from typing import Dict, List, Any, Optional, Callable, Type, AsyncGenerator, Union, Tuple, TypedDict
from openai import AsyncOpenAI 
from openai.types.chat import ChatCompletionMessage, ChatCompletionMessageToolCall
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, ChoiceDeltaToolCall
import os
import traceback
from datetime import datetime
import json
import uuid
import asyncio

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
    Base class for modular agents, managing a local set of tools
    and handling tool execution, including LLM interaction.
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
        self.tool_functions = {}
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
        
        self._tools: Dict[str, BaseTool] = {}
        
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
                "system_prompt_length": len(self.system_prompt),
                "examples_count": len(self.examples) if examples else 0,
            }
        )

    # --- Tool Management --- 
    def register_tool(
        self, 
        func: Callable[..., Any], 
        name: Optional[str] = None, 
        description: Optional[str] = None,
        tags: Optional[List[str]] = None,
        group: Optional[str] = None,
        max_retries: Optional[int] = None,
        retry_strategy: Optional[Union[RetryStrategy, str]] = None,
        retry_delay: Optional[float] = None,
        backoff_factor: Optional[float] = None,
        retry_on_exceptions: Optional[List[Type[Exception]]] = None,
        max_retry_time: Optional[float] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
        param_descriptions: Optional[Dict[str, str]] = None,
    ) -> BaseTool:
        import inspect 
        from .decorators import RetryStrategy

        tool_name = name or func.__name__
        if tool_name in self._tools:
            logger.warning(f"Tool '{tool_name}' already registered with agent '{self.name}'. Overwriting.")
        
        tool_description = description or inspect.getdoc(func) or "No description provided."
        
        if isinstance(retry_strategy, str):
            try:
                retry_strategy = RetryStrategy(retry_strategy.lower())
            except ValueError:
                logger.warning(f"Invalid retry_strategy '{retry_strategy}' passed to register_tool. Using default.")
                retry_strategy = None

        try:
            # Call BaseTool constructor synchronously again
            base_tool = BaseTool(
                # --- Pass arguments to BaseTool --- 
                func=func,
                name=tool_name,
                description=tool_description,
                tags=tags,
                group=group,
                max_retries=max_retries,
                retry_strategy=retry_strategy,
                retry_delay=retry_delay,
                backoff_factor=backoff_factor,
                retry_on_exceptions=retry_on_exceptions,
                max_retry_time=max_retry_time,
                examples=examples,
                param_descriptions=param_descriptions,
            )
            self._tools[tool_name] = base_tool
            logger.register_tool(tool_name, self.name)
            logger.info(f"Registered tool '{tool_name}' with agent '{self.name}'", 
                       event=LogEventType.SYSTEM_INFO,
                       agent=self.name,
                       tool=tool_name)
            return base_tool
        except Exception as e:
            logger.error(f"Failed to register tool '{tool_name}' with agent '{self.name}': {e}", exc_info=True)
            raise
            
    def list_tools(self, format: str = 'openai') -> List[Dict[str, Any]]:
        # (Implementation as before)
        if format == 'openai':
            return [tool.get_tool_response_schema() for tool in self._tools.values()]
        elif format == 'internal':
            return [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                    "tags": tool.tags,
                    "group": tool.group,
                }
                for tool in self._tools.values()
            ]
        elif format == 'names':
            return [tool.name for tool in self._tools.values()]
        else:
             raise ValueError(f"Unsupported format for list_tools: {format}")

    async def call_tool(self, tool_name: str, tool_call_id: Optional[str] = None, **kwargs: Any) -> Any:
        """
        Call a tool and track the interaction.
        
        Args:
            tool_name: Name of the tool to call
            tool_call_id: Optional ID for the tool call (actually parent LLM tool call ID)
            **kwargs: Arguments to pass to the tool
            
        Returns:
            The tool's response (ToolResponse object)
        """
        conversation_id = kwargs.pop('conversation_id', None)
        
        if tool_name not in self._tools:
            logger.error(f"Agent '{self.name}' attempted to call unknown tool '{tool_name}'")
            # Use ToolResponse imported at top
            error_response = ToolResponse(
                name=tool_name,
                result=None,
                call_id=None, # No call_id generated yet
                error=f"Tool '{tool_name}' is not registered with agent '{self.name}'.",
                error_type="UNKNOWN_TOOL",
                conversation_id=conversation_id
            )
            return error_response
        
        tool_instance = self._tools[tool_name]
        
        # Start tracking the tool call - THIS generates the specific tool call_id
        call_id = self.call_tracker.start_call(
            call_type="tool",
            parent_id=tool_call_id, # Confusingly named argument, this is the parent LLM tool_call ID
            agent_name=self.name,
            tool_name=tool_name
        )

        # Set context for logs during this specific tool call
        with logger.with_context(call_id=call_id, agent=self.name, tool=tool_name):
            # Use tracer for tool start event (removing redundant logger.info)
            tracer.log(
                LogEventType.TOOL_START,
                {"tool_name": tool_name, "arguments": kwargs},
                agent=self.name,
                tool=tool_name
            )

            try:
                # Add conversation_id back to kwargs before calling the tool
                if conversation_id is not None:
                    kwargs['conversation_id'] = conversation_id

                # Call the tool
                result = await tool_instance(**kwargs)

                # Create a ToolResponse (imported at top)
                tool_response = ToolResponse(
                    name=tool_name,
                    result=result,
                    call_id=call_id,
                    conversation_id=conversation_id
                )

                # End tracking the tool call
                self.call_tracker.end_call(
                    call_id=call_id,
                    result=tool_response
                )

                # Use tracer for tool end event (removing redundant logger.info)
                tracer.log(
                    LogEventType.TOOL_END,
                    {"tool_name": tool_name, "result": result},
                    agent=self.name,
                    tool=tool_name
                )
                
                return tool_response

            except Exception as e:
                 # Create a ToolResponse with error information (imported at top)
                error_response = ToolResponse(
                    name=tool_name,
                    result=None,
                    call_id=call_id,
                    error=str(e),
                    error_type=type(e).__name__,
                    conversation_id=conversation_id
                )

                # End tracking the tool call with error
                self.call_tracker.end_call(
                    call_id=call_id,
                    error=str(e)
                )

                # Add tracer logging for tool error
                tracer.log(
                    LogEventType.TOOL_ERROR,
                    {"tool_name": tool_name, "error": str(e)},
                    agent=self.name,
                    tool=tool_name
                )
                logger.error(f"Error calling tool '{tool_name}': {e}", exc_info=True) # Keep error logs
                return error_response

    # --- Core Agent Logic --- 
    
    async def call_agent(
        self,
        agent_name: str,
        message: str,
        history: Optional[List[Dict]] = None,
        stream: bool = True,
        parent_call_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> Any:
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
    ) -> Any:
        """
        Run the agent with the given message and history.
        
        Args:
            message: The message to process
            history: Optional conversation history
            stream: Whether to stream the response
            parent_call_id: ID of the parent call (if any)
            conversation_id: ID of the conversation (if any)
            message_id: ID of the message (if any). If None, a new ID will be generated.
            
        Returns:
            The agent's response
        """
        # Ensure message_id exists for this run
        current_message_id = message_id or str(uuid.uuid4())
        
        # Start tracking the agent run
        call_id = self.call_tracker.start_call(
            call_type="agent_run",
            parent_id=parent_call_id,
            agent_name=self.name,
            message=message
        )
        
        # Set context for logging for the *entire* duration of this run
        with logger.with_context(
            conversation_id=conversation_id,
            message_id=current_message_id,
            call_id=call_id,
            agent=self.name,
        ):
            # Capture IDs from context *within* the block for explicit passing
            log_context_ids = {
                "conversation_id": conversation_id,
                "message_id": current_message_id,
                "call_id": call_id,
                "agent": self.name
            }
            try:
                
                # Convert history to OpenAI format if provided
                messages = convert_to_openai_messages(history) if history else []
                
                # Add the system prompt
                messages.insert(0, {"role": "system", "content": self.system_prompt})
                
                # Add the current message
                messages.append({"role": "user", "content": message})
                
                # Run the conversation
                if stream:
                    # Pass captured IDs explicitly
                    # Assign the generator, do not await it
                    response = self._run_conversation_streaming(messages, log_context_ids, conversation_id)
                else:
                    response = await self._run_conversation_non_streaming(messages)
                    
                # End tracking the agent run
                self.call_tracker.end_call(
                    call_id=call_id,
                    result=response
                )
                
                # Log completion only if NOT streaming (stream logs itself)
                if not hasattr(response, '__aiter__'):
                    logger.info(
                        "Agent run completion event", # Generic message, logger adjusts
                        event=LogEventType.AGENT_END,
                        data={"response": response} # Pass response for logger to inspect
                    )
                
                return response
                
            except Exception as e:
                # End tracking the agent run with error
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
                
                # Create an AgentResponse with error information (imported at top)
                error_response = AgentResponse(
                    content=f"Error in agent run: {str(e)}",
                    error=str(e),
                    error_type=type(e).__name__,
                    conversation_id=conversation_id,
                    message_id=current_message_id
                )
                
                return error_response

    async def _run_conversation_streaming(self, messages: List[Dict[str, Any]], log_context_ids: Dict[str, str], conversation_id: str) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Run a conversation with streaming responses, handling LLM interaction and tool calls.
        
        Args:
            messages: List of message dictionaries (including system prompt)
            log_context_ids: Dictionary containing conversation_id, message_id, call_id, agent
            conversation_id: ID of the current conversation
            
        Yields:
            Response chunks (content or tool calls/results)
        """
        # Set up logging context
        message_id = log_context_ids.get("message_id", f"msg_{uuid.uuid4().hex[:8]}")
        log_context = {**log_context_ids, "message_id": message_id}
        
        # Track depth for multiple rounds of conversation
        depth = 0
        active_tool_execution_tasks = set()
        
        # Keep track of all chunks for final logging
        all_chunks = []

        # Yield stream start event
        stream_start = {
            "type": "stream_start",
            "role": "assistant"
        }
        all_chunks.append(stream_start)
        yield stream_start
        
        with logger.with_context(**log_context):
            logger.info(f"Starting agent streaming conversation")
        
        while depth < MAX_DEPTH:
            depth += 1
            
            llm_response_content = ""
            # Stores processed tool call info: tool_id -> {name, args_str}
            tool_calls_this_turn: Dict[str, Dict] = {}
            
            try:
                # Log the tools available to the agent for this call (only on first depth)
                openai_tools = self.list_tools(format='openai')
                # if depth == 1:
                    # with logger.with_context(**log_context):
                        # tool_names = [tool.name for tool in self._tools.values()]
                        # logger.info(f"Using tools: {tool_names}", data={"tool_count": len(tool_names), "depth": depth})
                
                openai_messages = convert_to_openai_messages(messages)
                
                # Generate dynamic system prompt with current tools if no system message exists
                if not openai_messages or openai_messages[0].get("role") != "system":
                    # Generate dynamic system prompt with current tools
                    current_system_prompt = get_system_prompt(
                        agent_type=self.name,
                        enabled_tools=[tool.name for tool in self._tools.values()],
                    )
                    openai_messages.insert(0, {"role": "system", "content": current_system_prompt})
                    with logger.with_context(**log_context):
                        logger.info(f"Added system prompt (streaming): {current_system_prompt[:100]}...")

                # Use the llm_service to get the stream generator
                stream = self.llm_service.create_stream(
                    messages=openai_messages,
                    model=self.llm_config.get("model"),
                    temperature=self.llm_config.get("temperature", 0.7),
                    tools=openai_tools,
                    tool_choice="auto"
                )
                
                # Maintain a mapping between tool call index and ID to handle missing IDs in chunks
                index_to_id_map = {}  # Maps index -> id
                pending_tool_calls = {}  # Store incomplete tool calls: id -> {name, args_chunks, is_name_complete, is_args_complete}
                
                # Process the stream
                async for chunk in stream:
                    if not isinstance(chunk, ChatCompletionChunk) or not chunk.choices:
                        continue

                    delta = chunk.choices[0].delta
                    finish_reason = chunk.choices[0].finish_reason
                    
                    # 1. Accumulate Text Content
                    if delta.content:
                        llm_response_content += delta.content
                        content_chunk = {
                            "type": "content",
                            "role": "assistant", 
                            "content": delta.content
                        }
                        all_chunks.append(content_chunk)
                        yield content_chunk

                    # 2. Process tool calls
                    if delta.tool_calls:
                        for tool_call_chunk in delta.tool_calls:
                            chunk_index = getattr(tool_call_chunk, 'index', None)
                            chunk_id = tool_call_chunk.id
                            chunk_func = tool_call_chunk.function
                            
                            # If we have an index but no ID, try to get ID from our mapping
                            if chunk_index is not None and not chunk_id and chunk_index in index_to_id_map:
                                chunk_id = index_to_id_map[chunk_index]
                                logger.debug(f"Recovered ID '{chunk_id}' for index {chunk_index}")
                            
                            # If we have an ID and index, update our mapping
                            if chunk_id and chunk_index is not None:
                                index_to_id_map[chunk_index] = chunk_id
                            
                            # If we still don't have an ID, log and skip
                            if not chunk_id:
                                with logger.with_context(**log_context):
                                    logger.warning(f"Tool call chunk received without ID and cannot map index: {tool_call_chunk}")
                                continue
                            
                            # Initialize or get tool call data
                            if chunk_id not in pending_tool_calls:
                                # Initialize with the defined structure
                                pending_tool_calls[chunk_id] = {
                                    "name": None,
                                    "args_chunks": [],
                                    "is_name_complete": False,
                                    "is_args_complete": False
                                }
                            
                            tool_call_data = pending_tool_calls[chunk_id]
                            
                            # Process function name
                            if chunk_func and chunk_func.name:
                                tool_call_data["name"] = chunk_func.name
                                tool_call_data["is_name_complete"] = True
                                
                                # Only emit tool_start event once when we first get the name
                                if chunk_id not in tool_calls_this_turn:
                                    # Create a properly structured tool start event for the frontend
                                    chunk = {
                                        "type": "tool_start",
                                        "role": "tool",
                                        "tool_call_id": chunk_id,
                                        "name": chunk_func.name,
                                        "content": ""  # Will be filled as we get argument chunks
                                    }
                                    all_chunks.append(chunk)
                                    yield chunk
                                    
                                    # Use tracer.log for tool start events - needed by tests
                                    tracer.log(
                                        LogEventType.TOOL_START,
                                        {
                                            "tool_name": chunk_func.name,
                                            "tool_call_id": chunk_id,
                                            "arguments": ""  # Will be updated as we get more chunks
                                        },
                                        agent=self.name,
                                        tool=chunk_func.name
                                    )
                                    
                                    # Initialize in main tracking dictionary
                                    tool_calls_this_turn[chunk_id] = {"name": chunk_func.name, "args_str": ""}
                            
                            # Process function arguments
                            if chunk_func and chunk_func.arguments:
                                tool_call_data["args_chunks"].append(chunk_func.arguments)
                                
                                # Update the accumulated args in the main tracking
                                if chunk_id in tool_calls_this_turn:
                                    tool_calls_this_turn[chunk_id]["args_str"] += chunk_func.arguments
                                    # Also update the content field of the tool_start event
                                    for i, event in enumerate(all_chunks):
                                        if (event.get("type") == "tool_start" and 
                                            event.get("tool_call_id") == chunk_id):
                                            all_chunks[i]["content"] = tool_calls_this_turn[chunk_id]["args_str"]
                                            break
                
                # After all chunks are processed, ensure tool calls data is fully assembled
                for tool_id, tool_data in pending_tool_calls.items():
                    if tool_id not in tool_calls_this_turn:
                        # Handle any tool calls that didn't get properly initialized
                        if tool_data["name"]:
                            tool_calls_this_turn[tool_id] = {
                                "name": tool_data["name"],
                                "args_str": "".join(tool_data["args_chunks"])
                            }
                
                # 3. Check for finish reason to end the stream
                if finish_reason:
                    with logger.with_context(**log_context):
                        logger.info(f"LLM stream finished.", data={"finish_reason": finish_reason})
                    if finish_reason == "stop": 
                        current_tool_call_id = None 
                    # break
            
            except Exception as e:
                # This block catches errors during chunk processing
                with logger.with_context(**log_context):
                    logger.error(f"Error during conversation stream processing: {str(e)}", exc_info=True)
                # Yield a final error chunk
                error_chunk = create_error_chunk(error_message=f"Error processing agent stream: {str(e)}")
                all_chunks.append(error_chunk)
                yield error_chunk
                return  # Stop processing on error
            
            # --- Post-Stream Processing --- 
            assistant_message = {"role": "assistant", "content": llm_response_content or None}
            if tool_calls_this_turn:
                # Convert processed calls back to OpenAI format for history
                assistant_message["tool_calls"] = [
                    {
                        "id": t_id,
                        "type": "function",
                        "function": {"name": t_info["name"], "arguments": t_info["args_str"]}
                    }
                    for t_id, t_info in tool_calls_this_turn.items()
                ]
            messages.append(assistant_message)
            
            if not tool_calls_this_turn:
                # with logger.with_context(**log_context):
                #     logger.info(f"Agent finished run. No tool calls requested.")
                break  # End conversation loop if no tools called
            
            # --- Tool Execution --- 
            tool_tasks = {}
            task_to_tool_id = {}
            
            for tool_id, tool_info in tool_calls_this_turn.items():
                tool_name = tool_info.get("name")
                tool_args_str = tool_info.get("args_str", "{}")
                
                if not tool_name:
                    with logger.with_context(**log_context):
                        logger.error(f"Could not execute tool call ID '{tool_id}' because its name was never received in the stream.")
                    error_chunk = create_error_chunk(f"Tool name missing for call ID {tool_id}", tool_call_id=tool_id)
                    all_chunks.append(error_chunk)
                    yield error_chunk
                    messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": "Tool name missing", "error_type": "STREAM_ERROR"})})
                    continue
                
                try:
                    # Ensure args_str is not empty before parsing
                    if not tool_args_str:
                        args = {}
                    else:
                        args = json.loads(tool_args_str)
                    
                    # Use self.call_tool which handles tracking and logging internally
                    task = asyncio.create_task(
                        self.call_tool(
                            tool_name=tool_name,
                            tool_call_id=tool_id,
                            conversation_id=conversation_id,
                            **args
                        )
                    )
                    tool_tasks[tool_id] = task
                    task_to_tool_id[task] = tool_id  # Map task back to ID
                    active_tool_execution_tasks.add(task)  # Track for this run
                
                except json.JSONDecodeError as e:
                    with logger.with_context(**log_context):
                        logger.error(f"JSON decode error for tool {tool_name} args (ID: {tool_id}): {e}")
                    error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=f"Invalid JSON arguments: {e}")
                    all_chunks.append(error_chunk)
                    yield error_chunk
                    messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": f"Invalid JSON arguments: {e}", "error_type": "JSON_DECODE_ERROR"})})
                
                except Exception as e:
                    with logger.with_context(**log_context):
                        logger.error(f"Error creating task for tool {tool_name} (ID: {tool_id}): {e}", exc_info=True)
                    error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=f"Failed to create execution task: {e}")
                    all_chunks.append(error_chunk)
                    yield error_chunk
                    messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": f"Failed to create task: {e}", "error_type": "TASK_CREATION_ERROR"})})
            
            if not tool_tasks:
                with logger.with_context(**log_context):
                    logger.warning("No valid tool tasks were created. Ending run.")
                break
            
            # Wait for tool results as they complete
            any_tool_succeeded = False
            pending = set(tool_tasks.values())
            tool_results_for_history = []  # Collect tool results for history
            
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    tool_id = task_to_tool_id[task]
                    tool_name = tool_calls_this_turn[tool_id]["name"]
                    if task in active_tool_execution_tasks:
                        active_tool_execution_tasks.remove(task)
                    
                    tool_result_content = ""
                    result_or_exc = None
                    try:
                        result_or_exc = task.result()  # Get result or raise exception
                    except Exception as e:
                        result_or_exc = e  # Capture exception
                    
                    if isinstance(result_or_exc, Exception):
                        with logger.with_context(**log_context):
                            logger.error(f"Caught exception from tool task (LLM ID: {tool_id}): {result_or_exc}")
                        tool_result_content = json.dumps({"error": str(result_or_exc), "error_type": type(result_or_exc).__name__})
                        error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=str(result_or_exc))
                        all_chunks.append(error_chunk)
                        yield error_chunk
                    
                    elif isinstance(result_or_exc, ToolResponse):
                        if result_or_exc.error:
                            with logger.with_context(**log_context):
                                logger.warning(f"Tool call failed (LLM ID: {tool_id}): {result_or_exc.error}")
                            tool_result_content = json.dumps({"error": result_or_exc.error, "error_type": result_or_exc.error_type})
                            error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=result_or_exc.error)
                            all_chunks.append(error_chunk)
                            yield error_chunk
                        else:
                            # Successful tool call
                            any_tool_succeeded = True
                            try:
                                tool_result_content = json.dumps(result_or_exc.result)
                                chunk = {
                                    "type": "tool_end",
                                    "role": "tool",
                                    "tool_call_id": tool_id,
                                    "name": result_or_exc.name,
                                    "content": tool_result_content
                                }
                                all_chunks.append(chunk)
                                yield chunk
                            except TypeError as json_err:
                                with logger.with_context(**log_context):
                                    logger.error(f"Tool result for {result_or_exc.name} not JSON serializable (LLM ID: {tool_id}): {json_err}")
                                tool_result_content = json.dumps({"error": f"Result not JSON serializable: {json_err}", "error_type": "SERIALIZATION_ERROR"})
                                error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=f"Result not JSON serializable: {json_err}")
                                all_chunks.append(error_chunk)
                                yield error_chunk
                    else:
                        # Handle raw result by wrapping it in a ToolResponse
                        try:
                            tool_response = ToolResponse(
                                name=tool_name,
                                result=result_or_exc,
                                call_id=tool_id,
                                conversation_id=conversation_id
                            )
                            any_tool_succeeded = True
                            tool_result_content = json.dumps(tool_response.result)
                            chunk = {
                                "type": "tool_end",
                                "role": "tool",
                                "tool_call_id": tool_id,
                                "name": tool_name,
                                "content": tool_result_content
                            }
                            all_chunks.append(chunk)
                            yield chunk
                        except TypeError as json_err:
                            # ... handle JSON serialization error ...
                            with logger.with_context(**log_context):
                                logger.error(f"Tool result for {tool_name} not JSON serializable (LLM ID: {tool_id}): {json_err}")

                    # Store the tool result for message history
                    tool_result = {"role": "tool", "tool_call_id": tool_id, "content": tool_result_content}
                    tool_results_for_history.append(tool_result)
                    messages.append(tool_result)
            
            # After processing all results for this turn, decide whether to continue
            if not any_tool_succeeded and depth >= MAX_DEPTH:
                with logger.with_context(**log_context):
                    logger.warning(f"No tools succeeded and max depth reached. Ending streaming conversation.")
                break
            elif not any_tool_succeeded:
                with logger.with_context(**log_context):
                    logger.warning("No tools succeeded this turn, continuing streaming conversation loop.")
                continue
            # If at least one tool succeeded, continue loop
        
        # --- Loop End ---
        if depth >= MAX_DEPTH:
            with logger.with_context(**log_context):
                logger.warning(f"Maximum conversation depth ({MAX_DEPTH}) reached during streaming.")
            error_chunk = create_error_chunk("Maximum conversation depth exceeded.")
            all_chunks.append(error_chunk)
            yield error_chunk
        
        # Clean up any remaining tasks
        tasks_to_cancel = list(active_tool_execution_tasks)
        for task in tasks_to_cancel:
            if not task.done():
                task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
        
        # --- Stream processing finished ---
        # Log the final accumulated response content and all chunks for this agent run
        with logger.with_context(**log_context):
            logger.info(
                "Agent streaming response completed",
                event=LogEventType.AGENT_END,
                data={
                    "response_content": llm_response_content,
                    "depth": depth
                }
            )
        
        # Yield a stream_end event to signal to the frontend that the stream has completed
        stream_end = {
            "type": "stream_end",
            "role": "assistant"
        }
        all_chunks.append(stream_end)
        yield stream_end

    async def _run_conversation_non_streaming(self, messages: List[Dict]) -> Dict[str, Any]:
        """Handles the conversation loop for non-streaming responses."""
        tool_results_history = [] # Store results for the final response dict
        all_events = [] # Track all events for consolidated logging
        depth = 0
        
        # Get log context from the current context
        log_context = {
            "conversation_id": conversation_id_var.get(None),
            "message_id": message_id_var.get(None),
            "call_id": call_id_var.get(None),
            "agent": self.name
        }
        
        with logger.with_context(**log_context):
            logger.info("Starting agent non-streaming conversation")
        
        try:
            while depth < MAX_DEPTH:
                depth += 1
                # Track depth event
                all_events.append({
                    "type": "depth",
                    "depth": depth
                })
                
                openai_tools = self.list_tools(format='openai')
                openai_messages = convert_to_openai_messages(messages) 
                
                # Generate dynamic system prompt with current tools if no system message exists
                if not openai_messages or openai_messages[0].get("role") != "system":
                    # Generate dynamic system prompt with current tools
                    current_system_prompt = get_system_prompt(
                        agent_type=self.name,
                        enabled_tools=[tool.name for tool in self._tools.values()],
                        # Could add examples or context here if needed
                    )
                    openai_messages.insert(0, {"role": "system", "content": current_system_prompt})

                try:
                    # --- Log the tools being sent to the LLM in non-streaming mode --- 
                    if depth == 1:  # Only log tools on first depth
                        with logger.with_context(**log_context):
                            logger.info(
                                "LLM request with tools",
                                event=LogEventType.LLM_REQUEST,
                                data={
                                    "tools_count": len(openai_tools),
                                    "model": self.llm_config.get("model"),
                                    "temperature": self.llm_config.get("temperature", 0.2),
                                    "request_type": "non-streaming"
                                }
                            )
                    
                    # Use the injected LLM service
                    completion = await self.llm_service.create_completion(
                        messages=openai_messages, 
                        model=self.llm_config.get("model"), 
                        temperature=self.llm_config.get("temperature", 0.2), # Note: different default temp here
                        tools=openai_tools
                    )
                    message = completion.choices[0].message 
                except Exception as e:
                    # Track error event
                    all_events.append({
                        "type": "error",
                        "error_type": "LLM_ERROR",
                        "error": str(e)
                    })
                    return {"error": f"LLM communication error: {e}", "tool_results": tool_results_history}

                # Append assistant message to conversation history
                messages.append(message.model_dump(exclude_unset=True))
                
                if not message.tool_calls:
                    # Track completion event
                    all_events.append({
                        "type": "completion",
                        "content": message.content,
                        "tool_calls": []
                    })
                    return {"response": message.content, "tool_results": tool_results_history}

                # --- Tool Execution --- 
                tool_tasks = {}
                # Need ChatCompletionMessageToolCall type hint if possible
                tool_call_details: Dict[str, Any] = {tc.id: tc for tc in message.tool_calls}
                
                for tool_call in message.tool_calls:
                    tool_name = tool_call.function.name
                    tool_id = tool_call.id
                    # Track tool start event
                    all_events.append({
                        "type": "tool_start",
                        "tool_name": tool_name,
                        "tool_id": tool_id
                    })
                    try:
                        args = json.loads(tool_call.function.arguments)
                        # Call self.call_tool directly - it handles its own logging and tracing
                        task = asyncio.create_task(self.call_tool(tool_name, tool_id, **args))
                        tool_tasks[tool_id] = task
                    except json.JSONDecodeError as e:
                        # Track error event
                        all_events.append({
                            "type": "error",
                            "error_type": "JSON_DECODE",
                            "tool_name": tool_name,
                            "tool_id": tool_id,
                            "error": str(e)
                        })
                        # Append error to messages history
                        messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": f"Invalid JSON arguments: {e}", "error_type": "DECODING_ERROR"})})
                    except Exception as e:
                        # Track error event
                        all_events.append({
                            "type": "error",
                            "error_type": "TASK_CREATION",
                            "tool_name": tool_name,
                            "tool_id": tool_id,
                            "error": str(e)
                        })
                        messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": f"Failed to create execution task: {e}", "error_type": "TASK_CREATION_ERROR"})})
                
                if not tool_tasks:
                    # Track warning event
                    all_events.append({
                        "type": "warning",
                        "message": "No valid tool tasks created"
                    })
                    return {"response": message.content, "tool_results": tool_results_history}
                     
                # Gather results
                results = await asyncio.gather(*tool_tasks.values(), return_exceptions=True)
                
                any_tool_succeeded = False
                for tool_id, result_or_exc in zip(tool_tasks.keys(), results):
                    tool_name = tool_call_details[tool_id].function.name
                    tool_result_for_history = "" # Content for the 'tool' role message
                    
                    if isinstance(result_or_exc, Exception):
                        # Track error event
                        all_events.append({
                            "type": "error",
                            "error_type": "TOOL_EXECUTION",
                            "tool_name": tool_name,
                            "tool_id": tool_id,
                            "error": str(result_or_exc)
                        })
                        # Create ToolError for consistent format
                        tool_err = ToolError(tool_name=tool_name, error_type="EXECUTION_EXCEPTION", message=str(result_or_exc), inputs=tool_call_details[tool_id].function.arguments)
                        tool_result_for_history = tool_err.model_dump_json()
                        # Add to tool results history with proper format
                        tool_results_history.append({
                            "name": tool_name,
                            "result": None,
                            "call_id": tool_id,
                            "error": str(result_or_exc),
                            "error_type": "EXECUTION_EXCEPTION"
                        })
                    elif isinstance(result_or_exc, ToolError):
                        # Track error event
                        all_events.append({
                            "type": "error",
                            "error_type": "TOOL_ERROR",
                            "tool_name": tool_name,
                            "tool_id": tool_id,
                            "error": result_or_exc.message
                        })
                        tool_result_for_history = result_or_exc.model_dump_json()
                        # Add to tool results history with proper format
                        tool_results_history.append({
                            "name": tool_name,
                            "result": None,
                            "call_id": tool_id,
                            "error": result_or_exc.message,
                            "error_type": result_or_exc.error_type
                        })
                    else:
                        # Tool succeeded
                        any_tool_succeeded = True
                        # Track success event
                        all_events.append({
                            "type": "tool_end",
                            "tool_name": tool_name,
                            "tool_id": tool_id,
                            "result": result_or_exc
                        })
                        # Add raw result to the final response dict
                        tool_results_history.append({
                            "name": tool_name,
                            "result": result_or_exc,
                            "call_id": tool_id
                        })
                        # Serialize for message history
                        try:
                            tool_result_for_history = json.dumps(result_or_exc)
                        except TypeError as json_err:
                            # Track error event
                            all_events.append({
                                "type": "error",
                                "error_type": "JSON_SERIALIZATION",
                                "tool_name": tool_name,
                                "tool_id": tool_id,
                                "error": str(json_err)
                            })
                            err_msg = f"Tool {tool_name} result type ({type(result_or_exc)}) not JSON serializable."
                            tool_result_for_history = json.dumps({"error": err_msg, "error_type": "SERIALIZATION_ERROR"})
                            # Also add error to results history
                            tool_results_history.append({
                                "name": tool_name,
                                "result": None,
                                "call_id": tool_id,
                                "error": err_msg,
                                "error_type": "SERIALIZATION_ERROR"
                            })
                    
                    # Append tool result message to history for next LLM call
                    messages.append({"role": "tool", "tool_call_id": tool_id, "content": tool_result_for_history})

                # Decide whether to continue loop
                if not any_tool_succeeded and depth >= MAX_DEPTH:
                    # Track warning event
                    all_events.append({
                        "type": "warning",
                        "message": "No tools succeeded and max depth reached"
                    })
                    break
                elif not any_tool_succeeded:
                    # Track warning event
                    all_events.append({
                        "type": "warning",
                        "message": "No tools succeeded, continuing loop"
                    })
                    continue 
                # Continue loop if tools succeeded
                 
            # --- Loop End --- 
            if depth >= MAX_DEPTH:
                # Track warning event
                all_events.append({
                    "type": "warning",
                    "message": f"Max depth ({MAX_DEPTH}) reached"
                })
                # Find last assistant message
                last_assistant_message = next((m['content'] for m in reversed(messages) if m['role'] == 'assistant' and m.get('content')), "Max depth reached without final content.")
                
                # Log final consolidated events
                with logger.with_context(**log_context):
                    logger.info(
                        "Agent non-streaming response completed",
                        event=LogEventType.AGENT_END,
                        data={
                            "response_content": last_assistant_message,
                            "events": all_events,
                            "tool_results": tool_results_history
                        }
                    )
                
                return {
                    "content": last_assistant_message,
                    "message_id": log_context["message_id"],
                    "tool_results": tool_results_history,
                    "conversation_id": log_context["conversation_id"]
                }
            
            # Should ideally not be reached if loop terminates correctly
            # Track warning event
            all_events.append({
                "type": "warning",
                "message": "Loop exited unexpectedly"
            })
            # Find last assistant message as fallback
            last_assistant_message = next((m['content'] for m in reversed(messages) if m['role'] == 'assistant' and m.get('content')), "Agent finished unexpectedly.")
            
            # Log final consolidated events
            with logger.with_context(**log_context):
                logger.info(
                    "Agent non-streaming response completed",
                    event=LogEventType.AGENT_END,
                    data={
                        "response_content": last_assistant_message,
                        "events": all_events,
                        "tool_results": tool_results_history
                    }
                )
            
            return {
                "content": last_assistant_message,
                "message_id": log_context["message_id"],
                "tool_results": tool_results_history,
                "conversation_id": log_context["conversation_id"]
            }
            
        except Exception as e:
            # Track error event
            all_events.append({
                "type": "error",
                "error_type": "UNEXPECTED_ERROR",
                "error": str(e)
            })
            
            # Log final consolidated events with error
            with logger.with_context(**log_context):
                logger.error(
                    "Agent non-streaming response failed",
                    event=LogEventType.AGENT_ERROR,
                    data={
                        "error": str(e),
                        "events": all_events,
                        "tool_results": tool_results_history
                    },
                    exc_info=True
                )
            
            # Find last assistant message as fallback
            last_assistant_message = next((m['content'] for m in reversed(messages) if m['role'] == 'assistant' and m.get('content')), "Agent finished with error.")
            return {
                "content": last_assistant_message,
                "message_id": log_context["message_id"],
                "tool_results": tool_results_history,
                "conversation_id": log_context["conversation_id"],
                "error": str(e),
                "error_type": type(e).__name__
            }

    # --- Tool Cancellation --- 
    async def cancel_tool_call_task(self, tool_call_id: str) -> bool:
        """Attempt to cancel an ongoing tool call task initiated by this agent.
        
        Note: Cancellation depends on the tool function cooperating with asyncio.CancelledError.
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
                # Log error but task is already removed from tracking
                logger.error(f"Error during cancellation of tool call {tool_call_id} for agent '{self.name}': {e}")
                return False
        elif task:
            # Task exists but is already done
            logger.warning(f"Agent '{self.name}' attempted to cancel tool call {tool_call_id} which was already done.")
            return False 
        else:
            # Task not found in active tracking
            logger.warning(f"Agent '{self.name}' attempted to cancel unknown or already completed tool call ID: {tool_call_id}")
            return False

    async def _call_tool(self, tool_name: str, tool_args: Dict[str, Any], log_context_ids: Dict[str, str]) -> Dict[str, Any]:
        """
        Call a tool with the given arguments.
        
        Args:
            tool_name: Name of the tool to call
            tool_args: Arguments to pass to the tool
            log_context_ids: Dictionary containing conversation_id, message_id, and call_id
            
        Returns:
            Tool response dictionary
        """
        tool_call_id = f"tool_{uuid.uuid4().hex[:8]}"
        
        # Update log context with tool call ID
        log_context = {
            **log_context_ids,
            "tool_call_id": tool_call_id,
            "call_id": tool_call_id  # Add call_id for test compatibility
        }
        
        try:
            logger.info(
                f"Calling tool {tool_name} with args: {tool_args}",
                event="tool_call_start",
                data=log_context,
                tool=tool_name
            )
            tool = self._tools[tool_name]
            result = await tool(**tool_args)
            logger.info(
                f"Tool {tool_name} returned: {result}",
                event="tool_call_end",
                data=log_context,
                tool=tool_name
            )
            return result
        except Exception as e:
            logger.error(
                f"Error calling tool {tool_name}: {str(e)}",
                event="tool_call_error",
                data=log_context,
                tool=tool_name,
                exc_info=True
            )
            return {"error": str(e)}
