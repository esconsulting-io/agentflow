import asyncio
import logging
import json
from uuid import uuid4
import time
from typing import Dict, List, Any, Optional, Callable, Type, AsyncGenerator, Union
from openai import AsyncOpenAI 
from openai.types.chat import ChatCompletionMessage, ChatCompletionMessageToolCall
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, ChoiceDeltaToolCall


# Assuming BaseTool and ToolError are accessible from this context
from .base_tool import BaseTool
from error_handling import ToolError
# Import utils from framework package
from .openai_utils import (
    convert_to_openai_messages,
    create_error_chunk,
)

# Framework imports
from .llm_service import LLMService # Import the protocol
# Import the registry from the new location
from .registry import agent_registry

# Import the prompt management system
from prompts import get_system_prompt

# --- ADD TRACER IMPORT --- 
from .request_tracer import get_tracer
# --- END TRACER IMPORT --- 

# Import decorators
from .decorators import RetryStrategy

logger = logging.getLogger(__name__)

# Constants
MAX_DEPTH = 5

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
            logger.info(f"Registered tool '{tool_name}' with agent '{self.name}'")
            return base_tool
        except Exception as e:
            logger.error(f"Failed to register tool '{tool_name}' with agent '{self.name}': {e}", exc_info=True)
            raise
            
    def list_tools(self, format: str = 'openai') -> List[Dict[str, Any]]:
        # (Implementation as before)
        if format == 'openai':
            return [tool.get_tool_definition() for tool in self._tools.values()]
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
        # (Implementation mostly as before, added tool_call_id pass-through if needed)
        if tool_name not in self._tools:
            logger.error(f"Agent '{self.name}' attempted to call unknown tool '{tool_name}'")
            return ToolError(
                 tool_name=tool_name,
                 error_type="UNKNOWN_TOOL",
                 message=f"Tool '{tool_name}' is not registered with agent '{self.name}'.",
                 inputs=kwargs,
                 is_retryable=False
             )
        
        tool_instance = self._tools[tool_name]
        logger.info(f"Agent '{self.name}' calling tool '{tool_name}' (ID: {tool_call_id})")
        
        # Add tracer logging for tool call
        tracer = get_tracer()
        
        # Log the tool request
        tracer.log(
            event="Tool call request",
            data={
                "tool_name": tool_name,
                "tool_call_id": tool_call_id,
                "inputs": kwargs
            },
            agent=self.name,
            level="INFO"
        )
        
        try:
            result = await tool_instance(**kwargs) # BaseTool handles internal retries
            
            # Log the tool response
            tracer.log(
                event="Tool call response",
                data={
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    "result_type": type(result).__name__,
                    "is_error": isinstance(result, ToolError)
                },
                agent=self.name,
                level="INFO"
            )
            
            if isinstance(result, ToolError):
                logger.error(f"Tool call '{tool_name}' (ID: {tool_call_id}) resulted in an error: {result.message}")
                
            return result
        except Exception as e:
            # Log exceptions that weren't caught by the BaseTool retry mechanism
            logger.error(f"Unhandled exception in tool call '{tool_name}' (ID: {tool_call_id}): {e}", exc_info=True)
            
            # Log the error in tracer
            tracer.log(
                event="Tool call exception",
                data={
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    "error": str(e)
                },
                agent=self.name,
                level="ERROR"
            )
            
            # Re-raise to let caller handle it
            raise

    # --- Core Agent Logic --- 
    
    async def run(
        self,
        message: str,
        history: Optional[List[Dict]] = None,
        stream: bool = True
    ) -> Any:
        """Main entry point. Handles message, calls LLM, manages tool calls, returns response."""
        logger.info(f"Agent '{self.name}' starting run (stream={stream}).")
        conversation = history or []
        conversation.append({"role": "user", "content": message})
        
        # Get the tracer instance
        tracer = get_tracer()
        
        # Log the run request
        tracer.log(
            event="Agent run request",
            data={
                "agent_name": self.name,
                "message": message,
                "stream": stream,
                "history_length": len(conversation)
            },
            agent=self.name,
            level="INFO"
        )
        
        if stream:
            return self._run_conversation_streaming(conversation)
        else:
            return await self._run_conversation_non_streaming(conversation)

    async def _run_conversation_streaming(self, messages: List[Dict]) -> AsyncGenerator[Dict[str, Any], None]:
        """Handles the conversation loop for streaming responses."""
        depth = 0
        active_tool_execution_tasks = set()
        # Get the tracer instance
        tracer = get_tracer()
        
        # Import necessary functions/types if not already globally available
        from .openai_utils import convert_to_openai_messages, create_error_chunk
        import json
        from uuid import uuid4 # Needed if creating tool IDs, though OpenAI provides them

        while depth < MAX_DEPTH:
            depth += 1
            logger.debug(f"Agent '{self.name}' streaming depth: {depth}")
            
            llm_response_content = ""
            # Stores processed tool call info: tool_id -> {name, args_str}
            tool_calls_this_turn : Dict[str, Dict] = {}
            # For assembling current tool call from stream chunks
            current_tool_call_id = None

            try:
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
                    logger.debug(f"Added system prompt (streaming): {current_system_prompt}")
                    
                # --- ADD DEBUG LOG FOR TOOLS --- 
                logger.debug(f"Agent '{self.name}' calling create_stream with tools: {json.dumps(openai_tools, indent=2)}")
                # --- END DEBUG LOG --- 
                
                # --- Log the tools being sent to the LLM --- 
                tracer.log(
                    event="Preparing LLM stream request",
                    data={
                        "tools_sent": openai_tools, # Log the actual tool definitions
                        "tools_count": len(openai_tools),
                        "model": self.llm_config.get("model"),
                        "temperature": self.llm_config.get("temperature", 0.7),
                        "request_type": "streaming"
                    },
                    agent=self.name,
                    level="DEBUG"
                )
                # --- End Tool Log ---
                
                # Use the injected LLM service
                stream = self.llm_service.create_stream(
                    messages=openai_messages, 
                    model=self.llm_config.get("model"), 
                    temperature=self.llm_config.get("temperature", 0.7),
                    tools=openai_tools
                )

                # Maintain a mapping between tool call index and ID to handle missing IDs in chunks
                index_to_id_map = {}  # Maps index -> id
                pending_tool_calls = {}  # Store incomplete tool calls: id -> {name, args_chunks, is_name_complete, is_args_complete}

                async for chunk in stream:
                    if not chunk or not chunk.choices:
                        continue
                    
                    delta = chunk.choices[0].delta
                    finish_reason = chunk.choices[0].finish_reason
                    
                    if delta.content:
                         llm_response_content += delta.content
                         yield {"type": "content", "data": delta.content}
                    
                    if delta.tool_calls:
                        # Process tool call chunks in a more robust way
                        for tool_call_chunk in delta.tool_calls:
                            chunk_index = tool_call_chunk.index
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
                                logger.warning(f"Tool call chunk received without ID and cannot map index: {tool_call_chunk}")
                                continue
                            
                            # Initialize or get tool call data
                            if chunk_id not in pending_tool_calls:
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
                                    logger.debug(f"Emitting tool_start for {chunk_func.name} (ID: {chunk_id})")
                                    yield {
                                        "type": "tool_start",
                                        "tool": chunk_func.name,
                                        "tool_call_id": chunk_id,
                                        "args_str": ""  # UI doesn't need args
                                    }
                                    
                                    # Initialize in main tracking dictionary
                                    tool_calls_this_turn[chunk_id] = {"name": chunk_func.name, "args_str": ""}
                            
                            # Process function arguments
                            if chunk_func and chunk_func.arguments:
                                tool_call_data["args_chunks"].append(chunk_func.arguments)
                                logger.debug(f"Added args chunk for {chunk_id}: '{chunk_func.arguments}'")
                                
                                # Update the accumulated args in the main tracking
                                if chunk_id in tool_calls_this_turn:
                                    tool_calls_this_turn[chunk_id]["args_str"] += chunk_func.arguments
                                    logger.debug(f"Updated args for {chunk_id}: '{tool_calls_this_turn[chunk_id]['args_str']}'")
                
                # After all chunks are processed, ensure tool calls data is fully assembled
                for tool_id, tool_data in pending_tool_calls.items():
                    if tool_id not in tool_calls_this_turn:
                        # Handle any tool calls that didn't get properly initialized
                        if tool_data["name"]:
                            tool_calls_this_turn[tool_id] = {
                                "name": tool_data["name"],
                                "args_str": "".join(tool_data["args_chunks"])
                            }
                            logger.info(f"Completed assembly of tool call {tool_id} ({tool_data['name']}) after stream finished")

                # Check finish reason after processing delta
                if finish_reason:
                     logger.debug(f"LLM stream finished with reason: {finish_reason}")
                     # If finished by stop, reset current markers
                     if finish_reason == "stop": 
                          current_tool_call_id = None 
                     # Implicitly break loop later if reason is 'stop' or depth limit reached
                          
            except Exception as e:
                logger.exception(f"Error during LLM stream for agent {self.name}")
                yield create_error_chunk(f"LLM communication error: {e}")
                return # Stop processing on LLM error
                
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
                logger.info(f"Agent '{self.name}' finished run. No tool calls requested this turn.")
                # Check finish reason from the *last* chunk if available
                # If finish_reason was 'stop', we are done.
                # If not tool calls and finish_reason wasn't stop, maybe log warning?
                break # End conversation loop if no tools called

            # --- Tool Execution --- 
            tool_tasks = {}
            task_to_tool_id = {}
            for tool_id, tool_info in tool_calls_this_turn.items():
                tool_name = tool_info.get("name") 
                tool_args_str = tool_info.get("args_str", "{}") 
                
                if not tool_name:
                     logger.error(f"Could not execute tool call ID '{tool_id}' because its name was never received in the stream.")
                     yield create_error_chunk(f"Tool name missing for call ID {tool_id}", tool_call_id=tool_id)
                     messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": "Tool name missing", "error_type": "STREAM_ERROR"})})
                     continue 
                     
                # LOGGING: Final args string before parsing
                logger.debug(f"FINAL args for {tool_name} (ID: {tool_id}): '{tool_args_str}'") 
                try:
                    # Ensure args_str is not empty before parsing
                    if not tool_args_str:
                         logger.warning(f"Arguments string for tool '{tool_name}' (ID: {tool_id}) is empty. Assuming empty dictionary {{}}.")
                         args = {}
                    else:
                         args = json.loads(tool_args_str)
                         
                    task = asyncio.create_task(self.call_tool(tool_name, tool_id, **args))
                    tool_tasks[tool_id] = task
                    task_to_tool_id[task] = tool_id # Map task back to ID
                    # Track task globally for cancellation api if needed
                    # self._active_tool_call_tasks[tool_id] = task 
                    active_tool_execution_tasks.add(task) # Track for this run
                except json.JSONDecodeError as e:
                    logger.error(f"JSON decode error for tool {tool_name} args (ID: {tool_id}): {e}")
                    yield create_error_chunk(f"Invalid JSON arguments for tool {tool_name}", tool_name=tool_name, tool_call_id=tool_id)
                    messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": f"Invalid JSON arguments: {e}", "error_type": "DECODING_ERROR"})})
                except Exception as e:
                    logger.error(f"Error creating task for tool {tool_name} (ID: {tool_id}): {e}", exc_info=True)
                    yield create_error_chunk(f"Failed to start tool {tool_name}", tool_name=tool_name, tool_call_id=tool_id)
                    messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": f"Failed to create execution task: {e}", "error_type": "TASK_CREATION_ERROR"})})
            
            if not tool_tasks:
                 logger.warning("No valid tool tasks were created. Ending run.")
                 break
                 
            # Wait for tool results as they complete
            any_tool_succeeded = False
            pending = set(tool_tasks.values())
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    tool_id = task_to_tool_id[task]
                    tool_name = tool_calls_this_turn[tool_id]["name"]
                    if task in active_tool_execution_tasks:
                        active_tool_execution_tasks.remove(task)
                    # self._active_tool_call_tasks.pop(tool_id, None) # Remove from global tracking
                    
                    tool_result_content = ""
                    result_or_exc = None
                    try:
                        result_or_exc = task.result() # Get result or raise exception
                    except Exception as e:
                         result_or_exc = e # Capture exception

                    if isinstance(result_or_exc, Exception):
                        logger.error(f"Error executing tool {tool_name} (ID: {tool_id}): {result_or_exc}", exc_info=True)
                        # Ensure inputs are dict, default if args_str was bad json
                        try: 
                            err_inputs = json.loads(tool_calls_this_turn[tool_id]["args_str"])
                        except: 
                            err_inputs = {"arguments_string": tool_calls_this_turn[tool_id]["args_str"]} # Fallback
                        tool_err = ToolError(tool_name=tool_name, error_type="EXECUTION_EXCEPTION", message=str(result_or_exc), inputs=err_inputs)
                        tool_result_content = tool_err.model_dump_json() 
                        yield create_error_chunk(f"Error during {tool_name} execution: {result_or_exc}", tool_name=tool_name, tool_call_id=tool_id)
                    elif isinstance(result_or_exc, ToolError):
                        logger.warning(f"Tool {tool_name} (ID: {tool_id}) returned a handled error: {result_or_exc.message}")
                        tool_result_content = result_or_exc.model_dump_json()
                        yield create_error_chunk(f"Tool {tool_name} failed: {result_or_exc.message}", tool_name=tool_name, tool_call_id=tool_id)
                    else:
                        # Tool succeeded
                        any_tool_succeeded = True
                        logger.info(f"Tool {tool_name} (ID: {tool_id}) executed successfully.")
                        try:
                            # Serialize result for history message
                            tool_result_content = json.dumps(result_or_exc)
                            # Yield the raw result in the stream event
                            yield {
                                "type": "tool_end",
                                "tool": tool_name,
                                "tool_call_id": tool_id,
                                "result": result_or_exc 
                            }
                        except TypeError as json_err:
                             logger.error(f"Tool {tool_name} result is not JSON serializable: {json_err}")
                             err_msg = f"Tool {tool_name} result type ({type(result_or_exc)}) not JSON serializable."
                             yield create_error_chunk(err_msg, tool_name=tool_name, tool_call_id=tool_id)
                             tool_result_content = json.dumps({"error": err_msg, "error_type": "SERIALIZATION_ERROR"})
                    
                    # Append result to message history for potential next LLM call
                    messages.append({"role": "tool", "tool_call_id": tool_id, "content": tool_result_content})
            
            # After processing all results for this turn, decide whether to continue
            if not any_tool_succeeded and depth >= MAX_DEPTH:
                 logger.warning(f"No tools succeeded and max depth reached. Ending streaming conversation.")
                 break # Exit the while loop
            elif not any_tool_succeeded:
                 logger.warning("No tools succeeded this turn, continuing streaming conversation loop.")
                 continue # Go to next iteration of while loop
            # If at least one tool succeeded, continue loop
            
        # --- Loop End --- 
        if depth >= MAX_DEPTH:
             logger.warning(f"Maximum conversation depth ({MAX_DEPTH}) reached during streaming.")
             yield create_error_chunk("Maximum conversation depth exceeded.")
             
        # Clean up any remaining tasks 
        # (Should be empty if loop completed normally, but handles cancellation/errors)
        tasks_to_cancel = list(active_tool_execution_tasks) 
        for task in tasks_to_cancel:
             if not task.done():
                 task.cancel()
                 # Also remove from global tracking if implementing cancellation API
                 # tool_id = task_to_tool_id.get(task)
                 # if tool_id: self._active_tool_call_tasks.pop(tool_id, None)
        if tasks_to_cancel:
             await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
             
        logger.info(f"Agent '{self.name}' finished streaming run.")
        yield {"type": "stream_end"} # Signal end of stream

    async def _run_conversation_non_streaming(self, messages: List[Dict]) -> Dict[str, Any]:
        """Handles the conversation loop for non-streaming responses."""
        tool_results_history = [] # Store results for the final response dict
        depth = 0
        
        while depth < MAX_DEPTH:
            depth += 1
            logger.debug(f"Agent '{self.name}' non-streaming depth: {depth}")
            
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
                tracer = get_tracer()
                tracer.log(
                    event="Preparing LLM completion request",
                    data={
                        "tools_sent": openai_tools, # Log the actual tool definitions
                        "tools_count": len(openai_tools),
                        "model": self.llm_config.get("model"),
                        "temperature": self.llm_config.get("temperature", 0.2),
                        "request_type": "non-streaming"
                    },
                    agent=self.name,
                    level="DEBUG"
                )
                # --- END TOOL LOG ---
                
                # Use the injected LLM service
                completion = await self.llm_service.create_completion(
                    messages=openai_messages, 
                    model=self.llm_config.get("model"), 
                    temperature=self.llm_config.get("temperature", 0.2), # Note: different default temp here
                    tools=openai_tools
                )
                message = completion.choices[0].message 
            except Exception as e:
                logger.exception(f"Error during LLM completion for agent {self.name}")
                return {"error": f"LLM communication error: {e}", "tool_results": tool_results_history}

            # Append assistant message to conversation history
            messages.append(message.model_dump(exclude_unset=True))
            
            if not message.tool_calls:
                logger.info(f"Agent '{self.name}' finished non-streaming run. No tool calls.")
                return {"response": message.content, "tool_results": tool_results_history}

            # --- Tool Execution --- 
            tool_tasks = {}
            # Need ChatCompletionMessageToolCall type hint if possible
            tool_call_details: Dict[str, Any] = {tc.id: tc for tc in message.tool_calls}
            
            for tool_call in message.tool_calls:
                tool_name = tool_call.function.name
                tool_id = tool_call.id
                logger.debug(f"Attempting tool call: {tool_name} (ID: {tool_id})")
                try:
                    args = json.loads(tool_call.function.arguments)
                    # Call self.call_tool directly
                    task = asyncio.create_task(self.call_tool(tool_name, tool_id, **args))
                    tool_tasks[tool_id] = task
                except json.JSONDecodeError as e:
                    logger.error(f"JSON decode error for tool {tool_name} args (ID: {tool_id}): {e}")
                    # Append error to messages history
                    messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": f"Invalid JSON arguments: {e}", "error_type": "DECODING_ERROR"})})
                except Exception as e:
                    logger.error(f"Error creating task for tool {tool_name} (ID: {tool_id}): {e}", exc_info=True)
                    messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": f"Failed to create execution task: {e}", "error_type": "TASK_CREATION_ERROR"})})
            
            if not tool_tasks:
                 logger.warning("No valid tool tasks created in non-streaming loop.")
                 return {"response": message.content, "tool_results": tool_results_history}
                 
            # Gather results
            results = await asyncio.gather(*tool_tasks.values(), return_exceptions=True)
            
            any_tool_succeeded = False
            for tool_id, result_or_exc in zip(tool_tasks.keys(), results):
                tool_name = tool_call_details[tool_id].function.name
                tool_result_for_history = "" # Content for the 'tool' role message
                
                if isinstance(result_or_exc, Exception):
                    logger.error(f"Error executing tool {tool_name} (ID: {tool_id}): {result_or_exc}", exc_info=True)
                    # Create ToolError for consistent format
                    tool_err = ToolError(tool_name=tool_name, error_type="EXECUTION_EXCEPTION", message=str(result_or_exc), inputs=tool_call_details[tool_id].function.arguments)
                    tool_result_for_history = tool_err.model_dump_json() 
                elif isinstance(result_or_exc, ToolError):
                    logger.warning(f"Tool {tool_name} (ID: {tool_id}) returned a handled error: {result_or_exc.message}")
                    tool_result_for_history = result_or_exc.model_dump_json()
                else:
                    # Tool succeeded
                    any_tool_succeeded = True
                    logger.info(f"Tool {tool_name} (ID: {tool_id}) executed successfully.")
                    # Add raw result to the final response dict
                    tool_results_history.append({"tool": tool_name, "result": result_or_exc, "id": tool_id})
                    # Serialize for message history
                    try:
                        tool_result_for_history = json.dumps(result_or_exc)
                    except TypeError as json_err:
                         logger.error(f"Tool {tool_name} result is not JSON serializable: {json_err}")
                         err_msg = f"Tool {tool_name} result type ({type(result_or_exc)}) not JSON serializable."
                         tool_result_for_history = json.dumps({"error": err_msg, "error_type": "SERIALIZATION_ERROR"})
                         # Also add error to results history?
                         tool_results_history.append({"tool": tool_name, "result": {"error": err_msg}, "id": tool_id})
                
                # Append tool result message to history for next LLM call
                messages.append({"role": "tool", "tool_call_id": tool_id, "content": tool_result_for_history})

            # Decide whether to continue loop
            if not any_tool_succeeded and depth >= MAX_DEPTH:
                 logger.warning(f"No tools succeeded and max depth reached. Ending non-streaming conversation.")
                 break
            elif not any_tool_succeeded:
                 logger.warning("No tools succeeded, continuing non-streaming conversation loop.")
                 continue 
            # Continue loop if tools succeeded
                 
        # --- Loop End --- 
        if depth >= MAX_DEPTH:
            logger.warning(f"Max depth ({MAX_DEPTH}) reached in non-streaming. Returning last assistant message.")
            # Find last assistant message
            last_assistant_message = next((m['content'] for m in reversed(messages) if m['role'] == 'assistant' and m.get('content')), "Max depth reached without final content.")
            return {"response": last_assistant_message, "tool_results": tool_results_history}
            
        # Should ideally not be reached if loop terminates correctly
        logger.error("Non-streaming conversation loop exited unexpectedly.")
        # Find last assistant message as fallback
        last_assistant_message = next((m['content'] for m in reversed(messages) if m['role'] == 'assistant' and m.get('content')), "Agent finished unexpectedly.")
        return {"response": last_assistant_message, "tool_results": tool_results_history}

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
