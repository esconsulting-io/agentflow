import os
import json
import logging
import asyncio
from typing import List, Dict, Any, AsyncGenerator, Union
from uuid import uuid4
import time

from openai import AsyncOpenAI
from openai.types.chat.chat_completion_chunk import (
    ChatCompletionChunk,
    Choice,
    ChoiceDelta,
    ChoiceDeltaToolCall,
    ChoiceDeltaToolCallFunction,
)
from dotenv import load_dotenv

from tools import mcp
from error_handling import AgentError # Keep if used directly, else remove
from .openai_utils import (
    convert_to_openai_messages,
    convert_mcp_tools_to_openai_format,
    create_error_chunk,
)
from .tool_processor import process_tool_call

# Configure logging
logger = logging.getLogger(__name__)

# Constants for the Completions class
MAX_DEPTH = 10
MAX_ERRORS = 3 # Note: This constant doesn't seem to be used currently

class Completions:
    """Handles interaction with OpenAI API for chat completions, including streaming and tool use."""
    
    # Class-level lock for tool loading synchronization
    _tools_lock = asyncio.Lock()
    
    def __init__(self, client: AsyncOpenAI):
        """Initialize the Completions handler.

        Args:
            client: An initialized AsyncOpenAI client instance.
        """
        self.client = client
        self.tools = None # Lazy-loaded tools
        self.active_tool_calls = {} # Track active tool call tasks for cancellation
        logger.info("Completions class initialized")

    async def load_tools(self):
        """Load tools from MCP, ensuring thread-safe initialization."""
        if self.tools is None:
            async with self._tools_lock:
                # Double-check locking pattern
                if self.tools is None:
                    try:
                        logger.info("Loading tools from MCP...")
                        self.tools = await mcp.list_tools()
                        logger.info(f"Loaded {len(self.tools)} tools from MCP")
                    except Exception as e:
                        logger.error(f"Failed to load tools from MCP: {e}")
                        self.tools = [] # Set to empty list on error to prevent repeated attempts

    async def ensure_tools_loaded(self):
        """Ensure tools are loaded before use, calling load_tools if necessary."""
        if self.tools is None:
            await self.load_tools()
        # Potential Improvement: Could add logic here to periodically refresh tools
        return self.tools

    async def cancel_tool_call(self, tool_call_id: str) -> bool:
        """Attempt to cancel an ongoing tool call task by its ID."""
        task = self.active_tool_calls.pop(tool_call_id, None)
        if task and not task.done():
            try:
                task.cancel()
                await task # Allow cancellation to propagate
                logger.info(f"Cancelled tool call {tool_call_id}")
                return True
            except asyncio.CancelledError:
                logger.info(f"Tool call {tool_call_id} cancellation confirmed.")
                return True
            except Exception as e:
                logger.error(f"Error during cancellation of tool call {tool_call_id}: {e}")
                # Task is already removed from tracking, but log the error
                return False
        elif task:
            logger.warning(f"Attempted to cancel tool call {tool_call_id} which was already done.")
            return False # Indicate it wasn't actively cancelled
        else:
            logger.warning(f"Attempted to cancel unknown tool call ID: {tool_call_id}")
            return False

    async def _create_stream(self, model: str, messages: List[Dict], temperature: float, tool_choice: str = "auto", tools: List[Dict] = None):
        """Initiate a streaming chat completion request to OpenAI.
        
        Assumes 'tools' are already in OpenAI format if provided.
        """
        # Remove redundant conversion - tools should be pre-formatted by the caller
        # openai_tools = []
        # if tools:
        #     openai_tools = convert_mcp_tools_to_openai_format(tools)
        
        tool_kwargs = {"tools": tools, "tool_choice": tool_choice} if tools else {}
        
        logger.debug(f"Creating stream with model={model}, temp={temperature}, tool_choice={tool_choice}, {len(tools) if tools else 0} tools.")
        return await self.client.chat.completions.create(
            model=model,
            messages=messages,
            stream=True,
            temperature=temperature,
            **tool_kwargs
        )
        
    async def _create_completion(self, model: str, messages: List[Dict], temperature: float, tool_choice: str = "auto", tools: List[Dict] = None):
        """Initiate a non-streaming chat completion request to OpenAI.

        Assumes 'tools' are already in OpenAI format if provided.
        """
        # Remove redundant conversion - tools should be pre-formatted by the caller
        # openai_tools = []
        # if tools:
        #      openai_tools = convert_mcp_tools_to_openai_format(tools)

        tool_kwargs = {"tools": tools, "tool_choice": tool_choice} if tools else {}

        logger.debug(f"Creating completion with model={model}, temp={temperature}, tool_choice={tool_choice}, {len(tools) if tools else 0} tools.")
        return await self.client.chat.completions.create(
            model=model,
            messages=messages,
            stream=False, # Explicitly False for non-streaming
            temperature=temperature,
            **tool_kwargs
        )

    async def generate(self, model: str, messages: List[Dict], tools: List[Dict], temperature: float = 0.7, depth: int = 0) -> AsyncGenerator:
        """Generate streaming response, handling tool calls and recursion."""
        if depth > MAX_DEPTH:
            logger.warning(f"Maximum conversation depth ({MAX_DEPTH}) reached.")
            yield create_error_chunk("Maximum conversation depth exceeded.", model)
            return

        active_tasks = set() # Keep track of tasks created in this specific call

        try:
            # Ensure tools are loaded (can be passed in or loaded here)
            if tools is None:
                tools = await self.ensure_tools_loaded()
                    
            openai_messages = convert_to_openai_messages(messages)
            stream = await self._create_stream(model, openai_messages, temperature, tools=tools)
            
            collected_tool_calls = []
            current_tool_call = None
            chunk_id = str(uuid4()) # Consistent ID for chunks from this turn

            # --- Stream Processing Loop --- 
            async for chunk in stream:
                if not chunk or not chunk.choices:
                    continue
                delta = chunk.choices[0].delta

                if delta.tool_calls:
                    streamed_tool_call = delta.tool_calls[0]
                    if streamed_tool_call.id:
                        # Start of a new tool call
                        if current_tool_call: # Append previous complete call
                            collected_tool_calls.append(current_tool_call)
                        current_tool_call = {
                            "id": streamed_tool_call.id,
                            "type": "function", # Assuming only function calls for now
                            "function": {
                                "name": streamed_tool_call.function.name,
                                "arguments": streamed_tool_call.function.arguments or ""
                            }
                        }
                        # Yield structured tool start event
                        yield {
                            "type": "tool_start",
                            "tool": current_tool_call["function"]["name"],
                            "tool_call_id": current_tool_call["id"]
                        }
                    elif streamed_tool_call.function.arguments and current_tool_call:
                        # Accumulate arguments for the current tool call
                        current_tool_call["function"]["arguments"] += streamed_tool_call.function.arguments
                    # Note: OpenAI stream might signal end implicitly or with null fields sometimes
                    # We handle the final appending after the loop
                
                elif delta.content:
                    # Yield content chunks directly (as OpenAI ChatCompletionChunk)
                    yield chunk
            
            # --- End of Stream Processing --- 

            # Append the last collected tool call
            if current_tool_call:
                collected_tool_calls.append(current_tool_call)
            
            executed_tool_info = [] # Store results for message history

            # --- Tool Execution Phase --- 
            if collected_tool_calls:
                logger.info(f"Executing {len(collected_tool_calls)} collected tool calls...")
                tasks = []
                for call_dict in collected_tool_calls:
                    try:
                        # Parse arguments just before execution
                        args = json.loads(call_dict["function"]["arguments"])
                        
                        # Create a simple object-like structure for process_tool_call if needed
                        # Or adjust process_tool_call to accept the dictionary directly
                        tool_call_obj = type('ToolCall', (), {
                            'id': call_dict["id"],
                            'function': type('Function', (), {
                                'name': call_dict["function"]["name"],
                                'arguments': call_dict["function"]["arguments"] # Pass original string args
                            })
                        })
                        
                        # Create task and track it for cancellation
                        task = asyncio.create_task(process_tool_call(tool_call_obj, args))
                        self.active_tool_calls[call_dict["id"]] = task
                        active_tasks.add(task) # Track tasks for this specific generate call
                        tasks.append((call_dict, task))
                    except json.JSONDecodeError as e:
                        logger.error(f"JSON decode error for tool {call_dict['function']['name']} args: {e}")
                        yield create_error_chunk(f"Invalid JSON arguments for tool {call_dict['function']['name']}", model, call_dict['function']['name'], call_dict['id'])
                    except Exception as e:
                         logger.error(f"Error creating task for tool {call_dict['function']['name']}: {e}")
                         yield create_error_chunk(f"Failed to start tool {call_dict['function']['name']}", model, call_dict['function']['name'], call_dict['id'])
                
                # Wait for all tool tasks to complete
                if tasks:
                    results = await asyncio.gather(*[task for _, task in tasks], return_exceptions=True)
                    
                    for (call_dict, _), result_or_exc in zip(tasks, results):
                        tool_call_id = call_dict['id']
                        tool_name = call_dict['function']['name']
                        # Stop tracking completed/failed tasks
                        self.active_tool_calls.pop(tool_call_id, None)
                        active_tasks.remove(_) # Remove task associated with this result/exception

                        if isinstance(result_or_exc, Exception):
                            logger.error(f"Error executing tool {tool_name} (ID: {tool_call_id}): {result_or_exc}")
                            yield create_error_chunk(f"Error executing tool {tool_name}: {result_or_exc}", model, tool_name, tool_call_id)
                            # Optionally add error message to history?
                        else:
                            # Tool succeeded
                            tool_result_data = result_or_exc # This is the dict from process_tool_call
                            logger.info(f"Tool {tool_name} (ID: {tool_call_id}) executed successfully.")
                            yield {
                                "type": "tool_end",
                                "tool": tool_name,
                                "tool_call_id": tool_call_id,
                                "result": tool_result_data["result"]
                            }
                            executed_tool_info.append(tool_result_data)
            
            # --- Conversation Continuation --- 
            if executed_tool_info: # Only continue if tools were actually executed
                logger.info("Tools executed, continuing conversation...")
                # Append assistant message (with tool calls) and tool results to history
                assistant_message = {
                    "role": "assistant",
                    "content": None, # No text content when making tool calls
                    "tool_calls": collected_tool_calls # Use the originally collected dicts
                }
                messages.append(assistant_message)
                
                for tool_info in executed_tool_info:
                    tool_result_message = {
                        "role": "tool",
                        "tool_call_id": tool_info["id"],
                        "content": tool_info["result"]
                    }
                    messages.append(tool_result_message)
                
                # Recursive call with updated messages
                async for chunk in self.generate(model, messages, tools, temperature, depth + 1):
                    yield chunk

        except asyncio.CancelledError:
             logger.warning("Generate task cancelled.")
             # Ensure any started tool calls within this scope are cancelled
             for task in active_tasks:
                 if not task.done():
                     task.cancel()
             await asyncio.gather(*active_tasks, return_exceptions=True) # Wait for cancellations
             raise # Re-raise CancelledError
        except Exception as e:
            logger.exception(f"Unexpected error in generate (depth {depth}): {e}") # Log with traceback
            yield create_error_chunk(f"Unexpected server error: {str(e)}", model)
        finally:
            # Clean up any remaining tracked active tool calls for this instance
            # This might be redundant if gather handles exceptions correctly, but safer
            remaining_ids = [tid for tid, task in self.active_tool_calls.items() if task in active_tasks]
            for tool_call_id in remaining_ids:
                task = self.active_tool_calls.pop(tool_call_id, None)
                if task and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass # Expected
                    except Exception as fin_e:
                        logger.error(f"Error during final cleanup cancellation of {tool_call_id}: {fin_e}")

    # --- Non-Streaming Method --- (Keep or remove based on need)
    async def handle_non_streaming(self, model: str, messages: List[Dict], tools: List[Dict], temperature: float = 0.7) -> Dict[str, Any]:
        """Handle non-streaming agent interactions with tool calls (iterative).
        
        Args:
            model: OpenAI model name.
            messages: Conversation history.
            tools: List of *enabled* tools (in OpenAI format) for this specific call. 
                   If None or empty, it might indicate an issue or no tools are allowed.
            temperature: Model temperature setting.
        """
        
        # Convert messages first
        openai_messages = convert_to_openai_messages(messages)
        tool_results_history = []
        max_iterations = 5 # Limit iterations to prevent loops
        
        # Determine the actual tools to use for the API call
        # The 'tools' argument now represents the *enabled* tools passed from the request.
        # No need to load all tools unless 'tools' is None/empty and we want to default to all.
        # For clarity, let's assume 'tools' being None/empty means NO tools are allowed for this call.
        if not tools:
            logger.info("Non-streaming call received no enabled tools. Proceeding without tools.")
            # We might need to make one call without tools to get a response
            try:
                 response = await self._create_completion(model, openai_messages, temperature, tools=None, tool_choice="none")
                 message = response.choices[0].message
                 return {"response": message.content, "tool_results": []}
            except Exception as e:
                 logger.exception(f"Error during initial non-streaming call without tools: {e}")
                 raise AgentError(f"Failed during non-streaming call: {e}")

        # If tools are provided (enabled tools), proceed with iterative calls
        logger.info(f"Non-streaming using {len(tools)} enabled tools.")
        current_tools_for_api = tools # Use the already provided (and presumably formatted) enabled tools

        for iteration in range(max_iterations):
            logger.info(f"Non-streaming iteration {iteration + 1}/{max_iterations}")
            try:
                # Pass the *currently enabled* tools for this iteration
                response = await self._create_completion(
                    model, 
                    openai_messages, 
                    temperature, 
                    tools=current_tools_for_api 
                    # Let tool_choice be auto initially, change to none later if needed
                )
                message = response.choices[0].message
                
                # Append assistant message to history
                openai_messages.append(message.model_dump(exclude_unset=True))
                
                if not message.tool_calls:
                    logger.info("Non-streaming finished: No further tool calls requested.")
                    return {
                        "response": message.content,
                        "tool_results": tool_results_history
                    }
                
                logger.info(f"Non-streaming: Received {len(message.tool_calls)} tool calls.")
                tasks = []
                current_tool_call_info = []
                for tool_call in message.tool_calls:
                    # Ensure the requested tool is in our *enabled* list for this call
                    requested_tool_name = tool_call.function.name
                    is_enabled = any(t['function']['name'] == requested_tool_name for t in current_tools_for_api)
                    
                    if not is_enabled:
                        logger.warning(f"Model requested disabled tool '{requested_tool_name}'. Skipping.")
                        # Add error message to history indicating tool was disabled?
                        tool_messages_for_history.append({
                             "role": "tool",
                             "tool_call_id": tool_call.id,
                             "content": f"Error: Tool '{requested_tool_name}' is not enabled for this request."
                         })
                        continue # Skip this tool call

                    try:
                        args = json.loads(tool_call.function.arguments)
                        task = asyncio.create_task(process_tool_call(tool_call, args)) 
                        tasks.append(task)
                        current_tool_call_info.append(tool_call)
                    except json.JSONDecodeError as e:
                         logger.error(f"Non-streaming JSON error for tool {tool_call.function.name}: {e}")
                         # Add error as tool result in history?
                         tool_messages_for_history.append({
                             "role": "tool",
                             "tool_call_id": tool_call.id,
                             "content": f"Error: Invalid JSON arguments provided for tool '{tool_call.function.name}'."
                         })
                    except Exception as e:
                         logger.error(f"Non-streaming task creation error for {tool_call.function.name}: {e}")
                         # Add generic error as tool result?
                         tool_messages_for_history.append({
                             "role": "tool",
                             "tool_call_id": tool_call.id,
                             "content": f"Error: Failed to create task for tool '{tool_call.function.name}'."
                         })
                
                if not tasks:
                     logger.warning("Non-streaming: No valid tool calls to execute in this iteration.")
                     # Need to decide if we should get a final response or break
                     # Let's try getting a final response without tools
                     break # Exit loop and go to final response generation

                results = await asyncio.gather(*tasks, return_exceptions=True)
                
                tool_messages_for_history = []
                for tool_call, result_or_exc in zip(current_tool_call_info, results):
                     if isinstance(result_or_exc, Exception):
                         logger.error(f"Non-streaming tool error for {tool_call.function.name}: {result_or_exc}")
                         tool_content = f"Error executing tool: {result_or_exc}"
                     else:
                         tool_result_data = result_or_exc
                         tool_content = tool_result_data["result"]
                         tool_results_history.append({
                             "tool": tool_result_data["tool"],
                             "result": tool_content
                         })
                     
                     tool_messages_for_history.append({
                         "role": "tool",
                         "tool_call_id": tool_call.id,
                         "content": tool_content
                     })
                
                openai_messages.extend(tool_messages_for_history)
                # Keep current_tools_for_api the same for the next iteration unless logic changes
                
            except Exception as e:
                 logger.exception(f"Error during non-streaming iteration {iteration + 1}: {e}")
                 raise AgentError(f"Failed during non-streaming call: {e}")

        logger.warning(f"Non-streaming reached max iterations ({max_iterations}). Getting final response.")
        # Get final response without allowing further tool calls
        final_response = await self._create_completion(model, openai_messages, temperature, tool_choice="none", tools=current_tools_for_api) # Pass tools used
        return {
            "response": final_response.choices[0].message.content,
            "tool_results": tool_results_history
        }

    # --- Runner Method --- 
    async def run(self, model: str, messages: List[Dict], temperature: float = 0.7, stream: bool = True) -> AsyncGenerator:
        """Main entry point to run the agent, choosing streaming or non-streaming."""
        # Optimization: Tool loading could happen once here if tools are static per run call
        # tools = await self.ensure_tools_loaded() # Load once here?

        if stream:
            async for chunk in self.generate(model, messages, None, temperature): # Pass None for tools initially
                yield chunk
        else:
            # Non-streaming returns a single dict, but run is an async generator
            result_dict = await self.handle_non_streaming(model, messages, None, temperature)
            yield result_dict 