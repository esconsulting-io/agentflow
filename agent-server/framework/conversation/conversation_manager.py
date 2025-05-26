"""
agent-server/framework/conversation/conversation_manager.py

This module contains the Conversation class, which serves as the central coordinator
for agent-based conversations. It handles:

1. LLM Interaction: Manages streaming and non-streaming communication with language models
2. Message History: Tracks and validates conversation context
3. Tool Execution: Coordinates tool calls with proper validation and error handling
4. Response Streaming: Processes streaming results for real-time UI updates
5. Tool Result Caching: Efficiently caches tool results to avoid redundant execution

Key features:
- Streaming support with clear chunk processing
- Robust error handling and validation
- Robust support for sub-agent interactions, including streamed output processing and result aggregation.
- Tool result caching for performance
- Extensible for future enhancements like UI components
"""

import asyncio
import json
import uuid
from asyncio import Queue
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar, Union, cast

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator, ValidationError
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

from ..enhanced_logger import get_logger, LogEventType
from ..models import (
    AgentResponse, ChunkType, ErrorOrigin, MessageRole, ToolResponse, create_error_chunk, LLMConfig
)
from ..llm_service import LLMService
from ..tool_manager import ToolManager
from ..utils.serialization import serialize_tool_result

logger = get_logger()

T = TypeVar('T')  # For generic type annotations

class Conversation:
    """
    Unified conversation handler that manages LLM interactions, tool execution,
    and history management with optimized streaming support.
    """
    
    # Configuration constants
    MAX_DEPTH = 10
    DEFAULT_TIMEOUT = 60.0
    QUEUE_TIMEOUT = 60.0  # Seconds to wait for queue items
    TOOL_TIMEOUT = 60.0   # Seconds to wait for tool execution
    BATCH_SIZE = 5  # Number of chunks to process in a batch
    
    # Add cache-related constants
    CACHE_SIZE = 1000  # Maximum cache entries
    CACHE_PURGE_PERCENTAGE = 20  # Percentage to remove when full (currently hardcoded to 50)
    
    def __init__(
        self,
        agent_name: str,
        agent_id: str,
        llm_service: LLMService, 
        tool_manager: ToolManager,
        system_prompt: str,
        llm_config: Dict[str, Any],
        tool_executor: Callable,
        on_tool_start: Optional[Callable] = None,
        on_tool_end: Optional[Callable] = None,
    ):
        """
        Initialize the conversation manager with all required components.
        
        Args:
            agent_name: Name of the agent
            agent_id: Unique ID for the agent
            llm_service: Service for communicating with LLMs
            tool_manager: Manager for tool registration and retrieval
            system_prompt: System prompt for the agent
            llm_config: Configuration for the LLM
            tool_executor: Function to execute tools
            on_tool_start: Optional callback for tool execution start
            on_tool_end: Optional callback for tool execution end
        """
        self.agent_name = agent_name
        self.agent_id = agent_id
        self.llm_service = llm_service
        self.tool_manager = tool_manager
        self.system_prompt = system_prompt
        self.on_tool_start = on_tool_start
        self.on_tool_end = on_tool_end
        self.logger = logger
        
        # Validate init parameters
        if not isinstance(llm_service, LLMService):
            raise ValueError("llm_service must implement the LLMService protocol")
        if not callable(tool_executor):
            raise ValueError("tool_executor must be callable")
            
        # Validate and store LLM config
        try:
            self.llm_config = LLMConfig.model_validate(llm_config).model_dump()
        except ValidationError as e:
            raise ValueError(f"Invalid llm_config: {e}")
            
        # Store the tool executor function
        self.tool_executor = tool_executor
            
        # State for tracking LLM streaming chunks
        self._current_stream_state = {}
        
        # Add to class initialization
        self._result_cache = {}
        self._cache_hits = set()
        self._cache_misses = set()
        
        # Use the class constant instead of hardcoded value
        self._MAX_CACHE_SIZE = self.CACHE_SIZE
        
        self.logger.debug(f"ConversationManager instance created for agent '{agent_name}', agent_run_id: {agent_id}")
    
    async def run(
        self,
        message: str,
        history: List[Dict[str, Any]],
        conversation_id: str,
        message_id: str,
        parent_call_id: Optional[str] = None,
        stream: bool = True,
    ) -> Union[AgentResponse, AsyncGenerator[Dict[str, Any], None]]:
        """
        Process a user message with streaming or non-streaming response.
        
        Args:
            message: The user's message
            history: Conversation history
            conversation_id: Unique ID for the conversation
            message_id: Unique ID for this message
            parent_call_id: Optional ID of the parent call
            stream: Whether to stream the response
            
        Returns:
            Either an AgentResponse object (non-streaming) or an
            async generator yielding response chunks (streaming)
        """
        run_id = f"run_{uuid.uuid4().hex[:8]}"
        
        # Set up the execution context with BOTH run_id AND execution_id
        execution_context = self._create_execution_context(
            conversation_id=conversation_id,
            message_id=message_id,
            run_id=run_id,
            execution_id=run_id,  # Explicitly set execution_id equal to run_id
            parent_call_id=parent_call_id
        )
        
        # Prepare history with system prompt
        history = self._prepare_history(history)
        
        if stream:
            return self._run_streaming(
                message=message,
                history=history,
                execution_context=execution_context
            )
        else:
            return await self._run_non_streaming(
                message=message,
                history=history,
                execution_context=execution_context
            )
    
    async def _run_streaming(
        self,
        message: str,
        history: List[Dict[str, Any]],
        execution_context: Dict[str, Any]
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Process a conversation with streaming response.
        
        Args:
            message: User message
            history: Formatted conversation history
            execution_context: Execution context dictionary
            
        Yields:
            Response chunks for streaming to client
        """
        # Initialize state for this conversation
        depth = 0
        chunk_queue: Queue[Optional[Dict[str, Any]]] = Queue()
        executor_tasks: List[asyncio.Task] = []
        conversation_id = execution_context['conversation_id']
        run_id = execution_context['run_id']
        
        # Reset stream state for this run
        self._current_stream_state = {
            "pending_tool_calls": {},
            "aggregated_content": "",
            "finish_reason": None
        }
        
        # Start the stream
        yield {"type": ChunkType.STREAM_START, "role": MessageRole.ASSISTANT}
        self.logger.debug(f"ConversationManager: Streaming run initiated (run_id={run_id})")
        
        try:
            # Setup cancellation handling
            cancel_event = asyncio.Event()
            
            # Add the user message to history
            current_messages = history + [{"role": "user", "content": message}]
            
            # Main conversation loop
            while depth < self.MAX_DEPTH:
                depth += 1
                self.logger.debug(f"ConversationManager: Starting turn/depth {depth} (run_id={run_id})")
                
                # --- Stage 1: Process LLM turn ---
                turn_execution_context = execution_context.copy()
                turn_execution_context['current_depth'] = depth
                
                llm_result = await self._process_llm_turn(
                    messages=current_messages,
                    execution_context=turn_execution_context,
                    chunk_queue=chunk_queue
                )
                
                # Check if LLM processing failed
                if not llm_result:
                    self.logger.warning("LLM processing failed or returned no result")
                    break
                                
                # Extract results
                assistant_content = llm_result["content"] or ""  # Ensure content is never None
                tool_calls = llm_result["tool_calls"]
                finish_reason = llm_result["finish_reason"]
                
                # --- Stage 2: Append assistant message to history ---
                current_messages.append({
                    "role": MessageRole.ASSISTANT,
                    "content": assistant_content,
                    "tool_calls": [
                        {
                            "id": tool_call_id,
                            "type": "function",
                            "function": {
                                "name": tool_info["name"],
                                "arguments": tool_info["args_str"]
                            }
                        } for tool_call_id, tool_info in tool_calls.items()
                    ] if tool_calls else None
                })
                
                # --- Stage 3: Execute tools and process content ---
                tool_results = {}
                if tool_calls:
                    # Execute tools once with the proper context - not repeatedly in a loop
                    executor_tasks = await self._execute_tools_streaming(
                        tool_calls=tool_calls,
                        chunk_queue=chunk_queue,
                        execution_context=execution_context
                    )
                    
                    # Consume and forward chunks from the queue
                    async for chunk in self._process_streaming_queue(
                        queue=chunk_queue,
                        expected_task_count=len(executor_tasks)
                    ):
                        yield chunk
                        
                        # Collect tool results for history
                        if chunk.get("type") == ChunkType.TOOL_END and "tool_call_id" in chunk:
                            tool_results[chunk["tool_call_id"]] = chunk.get("content", json.dumps(None))
                    
                    # Ensure all tasks complete
                    if executor_tasks:
                        # Add a timeout to asyncio.gather to prevent indefinite waiting
                        try:
                            await asyncio.wait_for(
                                asyncio.gather(*executor_tasks, return_exceptions=True),
                                timeout=self.TOOL_TIMEOUT
                            )
                        except asyncio.TimeoutError:
                            self.logger.warning("Tool execution timed out, but will continue conversation")
                            # Send a recovery signal
                            yield {
                                "type": ChunkType.TIMEOUT_RECOVERY if hasattr(ChunkType, 'TIMEOUT_RECOVERY') else "timeout_recovery",
                                "message": "Tool execution took longer than expected"
                            }
                else:
                    # No tool calls, but still process queue for content chunks
                    async for chunk in self._process_streaming_queue(
                        queue=chunk_queue,
                        expected_task_count=0,
                    ):
                        yield chunk
                
                # --- Stage 4: Append tool results to history ---
                for tool_call_id, tool_info in tool_calls.items():
                    tool_name = tool_info.get("name", "unknown_tool")
                    
                    # Check if we have a result or if there was an error
                    if tool_call_id in tool_results:
                        result = tool_results[tool_call_id]
                    else:
                        # Format error message with proper spacing
                        error_message = f"Tool '{tool_name}' execution failed or returned no result."  # Add period
                        result = json.dumps({
                            "error": error_message,
                            "tool_name": tool_name,
                            "error_type": "EXECUTION_ERROR"
                        })
                    
                    current_messages.append({
                        "role": MessageRole.TOOL,
                        "tool_call_id": tool_call_id,
                        "name": tool_name,
                        "content": result
                    })
                
                # --- Stage 5: Loop continuation decision ---
                if finish_reason != "tool_calls" or not tool_calls:
                    self.logger.debug(f"ConversationManager: Loop ended. Finish reason: {finish_reason} (run_id={run_id})")
                    break
                
                # The agent is continuing after executing tools - yield a turn boundary marker
                yield {
                    "type": ChunkType.TURN_BOUNDARY if hasattr(ChunkType, 'TURN_BOUNDARY') else "turn_boundary",
                    "role": MessageRole.ASSISTANT
                }
                
                self.logger.debug(f"ConversationManager: Completed depth {depth}, continuing conversation")
            
            # Check if we hit MAX_DEPTH
            if depth >= self.MAX_DEPTH:
                self.logger.warning(f"Maximum conversation depth ({self.MAX_DEPTH}) reached")
                yield create_error_chunk(
                    error_message=f"Maximum conversation depth ({self.MAX_DEPTH}) reached",
                    execution_context=execution_context
                )
            
            # First send sentinel if needed
            if chunk_queue and executor_tasks == []:
                await self._safe_put_queue(chunk_queue, None)
            # Then signal stream end
            yield {"type": ChunkType.STREAM_END, "role": MessageRole.ASSISTANT}
            
        except asyncio.CancelledError:
            # Clean shutdown on cancellation
            self.logger.info("Conversation processing cancelled")
            for task in executor_tasks:
                task.cancel()
            raise
        except Exception as e:
            self.logger.error(f"Error in streaming conversation: {e}", exc_info=True)
            yield create_error_chunk(
                error_message=f"Conversation error: {str(e)}",
                execution_context=execution_context
            )
            yield {"type": ChunkType.STREAM_END, "role": MessageRole.ASSISTANT}
            for task in executor_tasks:
                if not task.done():
                    task.cancel()
        finally:
            # Clean up any lingering state
            self._current_stream_state = {}
    
    async def _run_non_streaming(
        self, 
        message: str,
        history: List[Dict[str, Any]],
        execution_context: Dict[str, Any]
    ) -> AgentResponse:
        """
        Process a conversation with non-streaming response.
        
        Args:
            message: User message
            history: Formatted conversation history
            execution_context: Execution context dictionary
            
        Returns:
            AgentResponse with the final response and tool results
        """
        depth = 0
        final_content = ""
        tool_results = []
        run_id = execution_context.get('run_id')
        conversation_id = execution_context.get('conversation_id')
        message_id = execution_context.get('message_id')
        
        try:
            # Add the user message to history
            current_messages = history + [{"role": "user", "content": message}]
            
            while depth < self.MAX_DEPTH:
                depth += 1
                self.logger.debug(f"ConversationManager: Starting turn/depth {depth} (run_id={run_id})")
                
                # MODIFICATION: Ensure 'current_depth' is correctly added
                turn_execution_context = execution_context.copy()
                turn_execution_context['current_depth'] = depth

                # Process LLM turn (non-streaming)
                llm_result = await self._process_llm_turn(
                    messages=current_messages,
                    execution_context=turn_execution_context # Use updated context
                )
                
                if not llm_result:
                    raise ValueError("Failed to get response from LLM")
                
                assistant_content = llm_result.get("content", "")
                tool_calls = llm_result.get("tool_calls", {})
                finish_reason = llm_result.get("finish_reason")
                
                # Add assistant message to history
                current_messages.append({
                    "role": MessageRole.ASSISTANT, 
                    "content": assistant_content,
                    "tool_calls": [
                        {
                            "id": tool_call_id,
                            "type": "function",
                            "function": {
                                "name": tool_info["name"],
                                "arguments": tool_info["args_str"]
                            }
                        } for tool_call_id, tool_info in tool_calls.items()
                    ] if tool_calls else None
                })
                
                # Set as final content (will be overwritten if loop continues)
                final_content = assistant_content
                
                # Execute tools if present
                if tool_calls and finish_reason == "tool_calls":
                    # Execute tools synchronously
                    current_tool_results = await self._execute_tools_non_streaming(
                        tool_calls=tool_calls,
                        execution_context=execution_context
                    )
                    
                    # Add results to the list
                    tool_results.extend(current_tool_results)
                    
                    # Add tool responses to history
                    for tool_result in current_tool_results:
                        current_messages.append({
                            "role": MessageRole.TOOL,
                            "tool_call_id": tool_result.llm_tool_call_id,
                            "content": serialize_tool_result(tool_result)
                        })
                    
                    # Continue loop if tools were called
                    continue
                
                self.logger.debug(f"ConversationManager: Loop ended. Finish reason: {finish_reason} (run_id={run_id})")
                break
            
            # Check if we hit MAX_DEPTH
            if depth >= self.MAX_DEPTH:
                self.logger.warning(f"Maximum conversation depth ({self.MAX_DEPTH}) reached")
            
            # Create and return the final response
            return AgentResponse(
                content=final_content,
                message_id=message_id,
                conversation_id=conversation_id,
                tool_results=tool_results,
                error=None,
                error_type=None
            )
            
        except Exception as e:
            self.logger.error(f"Error in non-streaming conversation: {e}", exc_info=True)
            return AgentResponse(
                content=f"Error: {str(e)}",
                message_id=message_id,
                conversation_id=conversation_id,
                tool_results=tool_results,
                error=str(e),
                error_type=type(e).__name__
            )
    
    async def _process_llm_turn(
        self,
        messages: List[Dict[str, Any]],
        execution_context: Dict[str, Any],
        chunk_queue: Optional[Queue[Optional[Dict[str, Any]]]] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Process a single LLM turn, with streaming if a queue is provided.
        
        Args:
            messages: Formatted conversation messages
            execution_context: Execution context dictionary
            chunk_queue: Optional queue for streaming chunks
            
        Returns:
            Dictionary with LLM response content, tool calls, and finish reason,
            or None if processing failed
        """
        run_id = execution_context.get('run_id')
        agent_name_for_log = execution_context.get('agent_name', 'UnknownAgent')
        current_depth_for_log = execution_context.get('current_depth', 'N/A')

        # Summarized logging for LLM history
        log_parts = [f"LLM Call for Agent: {agent_name_for_log} (Run ID: {run_id}, Depth: {current_depth_for_log})"]
        if messages:
            system_prompt_summary = "SystemPrompt(present)" if messages[0].get("role") == "system" else "SystemPrompt(not leading)"
            log_parts.append(f"  History Summary: {len(messages)} messages. First: {system_prompt_summary}.")
            if len(messages) > 1:
                last_user_msg = next((msg for msg in reversed(messages) if msg.get("role") == "user"), None)
                if last_user_msg and last_user_msg.get("content"):
                    content_preview = str(last_user_msg.get("content", ""))[:70]
                    log_parts.append(f"  Last User Msg Preview: {content_preview}{'...' if len(str(last_user_msg.get('content', ''))) > 70 else ''}")
        
        # For structured logging (e.g., ELK, Datadog), still provide full messages if needed,
        # but the console log (from the main message) will be summarized.
        # If your console logger still prints 'extra' verbosely, you might adjust your logger's formatter.
        self.logger.info(" ".join(log_parts), extra={"llm_messages_structured": messages}) # Main message is summarized
        
        streaming = chunk_queue is not None
        
        try:
            if streaming:
                # Reset stream state for this turn
                self._current_stream_state = {
                    "pending_tool_calls": {},  # Indexed by call index
                    "aggregated_content": "",
                    "finish_reason": None
                }
                
                # Process streaming LLM turn
                async for chunk in self.llm_service.create_stream(
                    messages=messages,
                    model=self.llm_config.get("model"),
                    temperature=self.llm_config.get("temperature", 0.7),
                    tools=self.tool_manager.get_openai_tools(),
                    tool_choice="auto" if self.tool_manager.get_openai_tools() else None
                ):
                    # Process the chunk and update stream state
                    processed_chunk = self._process_llm_chunk(chunk, execution_context)
                    if processed_chunk and chunk_queue:
                        await self._safe_put_queue(chunk_queue, processed_chunk)
                
                # Finalize and return the aggregated response
                return self._finalize_llm_response()
            else:
                # Process non-streaming LLM turn
                completion = await self.llm_service.create_completion(
                    messages=messages,
                    model=self.llm_config.get("model"),
                    temperature=self.llm_config.get("temperature", 0.7),
                    tools=self.tool_manager.get_openai_tools(),
                    tool_choice="auto" if self.tool_manager.get_openai_tools() else None
                )
                
                # Parse the result
                assistant_message = completion.choices[0].message
                
                # Return structured result
                return {
                    "content": assistant_message.content or "",
                    "tool_calls": self._parse_tool_calls(assistant_message.tool_calls),
                    "finish_reason": completion.choices[0].finish_reason
                }
                
        except Exception as e:
            self.logger.error(f"Error processing LLM turn: {e}", exc_info=True)
            error_chunk = create_error_chunk(
                error_message=f"LLM processing error: {str(e)}",
                execution_context=execution_context
            )
            
            if streaming and chunk_queue:
                await self._safe_put_queue(chunk_queue, error_chunk)
            
            return None
    
    def _process_llm_chunk(
        self, 
        chunk: ChatCompletionChunk, 
        execution_context: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """
        Process a single LLM chunk, updating the stream state.
        
        Args:
            chunk: Raw chunk from LLM service
            execution_context: Execution context
            
        Returns:
            Processed chunk for forwarding to client, or None if not needed
        """
        if not chunk.choices:
            return None
            
        choice = chunk.choices[0]
        delta = choice.delta
        
        # Update finish reason if present
        if choice.finish_reason:
            self._current_stream_state["finish_reason"] = choice.finish_reason
            
        # Process content if present
        if delta.content:
            self._current_stream_state["aggregated_content"] += delta.content
            return {
                "type": ChunkType.CONTENT,
                "content": delta.content,
                "role": MessageRole.ASSISTANT,
                "execution_context": execution_context
            }
            
        # Process tool calls if present
        if delta.tool_calls:
            for tool_call in delta.tool_calls:
                index = tool_call.index
                
                # Initialize this tool call if needed
                if index not in self._current_stream_state["pending_tool_calls"]:
                    self._current_stream_state["pending_tool_calls"][index] = {
                        "id": None,
                        "name": None,
                        "args_chunks": []
                    }
                
                pending_call = self._current_stream_state["pending_tool_calls"][index]
                
                # Update ID if received
                if hasattr(tool_call, "id") and tool_call.id:
                    pending_call["id"] = tool_call.id
                    
                # Update name if received
                if (hasattr(tool_call, "function") and 
                    tool_call.function and 
                    hasattr(tool_call.function, "name") and
                    tool_call.function.name):
                    pending_call["name"] = tool_call.function.name
                    
                # Update arguments if received
                if (hasattr(tool_call, "function") and 
                    tool_call.function and 
                    hasattr(tool_call.function, "arguments") and
                    tool_call.function.arguments):
                    pending_call["args_chunks"].append(tool_call.function.arguments)
            
            # No chunk to forward for tool calls during accumulation
            return None
            
        return None
    
    def _finalize_llm_response(self) -> Dict[str, Any]:
        """
        Finalize the LLM response from the accumulated stream state.
        
        Returns:
            Dictionary with content, tool calls, and finish reason
        """
        # Extract the aggregated content
        content = self._current_stream_state.get("aggregated_content", "")
        finish_reason = self._current_stream_state.get("finish_reason")
        
        # Process pending tool calls
        tool_calls = {}
        for index, pending_call in self._current_stream_state.get("pending_tool_calls", {}).items():
            call_id = pending_call.get("id")
            tool_name = pending_call.get("name")
            
            # Skip invalid tool calls
            if not call_id or not tool_name:
                self.logger.warning(f"Skipping invalid tool call at index {index}: missing ID or name")
                continue
                
            # Combine argument chunks
            args_str = "".join(pending_call.get("args_chunks", []))
            
            # Add to final tool calls
            tool_calls[call_id] = {
                "name": tool_name,
                "args_str": args_str
            }
            
        return {
            "content": content,
            "tool_calls": tool_calls,
            "finish_reason": finish_reason
        }
    
    async def _execute_tools_streaming(
        self,
        tool_calls: Dict[str, Dict[str, str]], # args_str is str
        chunk_queue: Queue[Optional[Dict[str, Any]]],
        execution_context: Dict[str, Any]
    ) -> List[asyncio.Task]:
        """
        Launch tool execution tasks and return immediately.
        
        Args:
            tool_calls: Parsed tool calls from LLM
            chunk_queue: Queue for streaming results
            execution_context: Execution context dictionary
            
        Returns:
            List of launched asyncio tasks
        """
        tasks = []
        run_id = execution_context.get('run_id')
        
        for tool_call_id, tool_info in tool_calls.items():
            tool_name = tool_info.get("name")
            args_str = tool_info.get("args_str", "{}")
            
            # Validate the tool exists
            if not self.tool_manager.get_tool(tool_name):
                await self._handle_tool_error(
                    tool_name=tool_name or "unknown_tool", # Provide a fallback if tool_name is None
                    tool_call_id=tool_call_id, error=f"Tool '{tool_name}' not found",
                    error_type="ToolNotFoundError", chunk_queue=chunk_queue, execution_context=execution_context
                )
                continue
            
            # Parse and validate arguments
            try:
                args = json.loads(args_str) if args_str else {}
                validated_args = self._validate_tool_args(tool_name, args)
            except (json.JSONDecodeError, ValidationError) as e:
                await self._handle_tool_error(
                    tool_name=tool_name, tool_call_id=tool_call_id, error=f"Invalid arguments: {str(e)}",
                    error_type=type(e).__name__, chunk_queue=chunk_queue, execution_context=execution_context
                )
                continue
                
            # Create the tool execution task
            task = asyncio.create_task(
                self._execute_single_tool_streaming(
                    tool_name=tool_name, tool_call_id=tool_call_id, validated_args=validated_args,
                    chunk_queue=chunk_queue, execution_context=execution_context
                ),
                name=f"tool_{tool_call_id}"
            )
            tasks.append(task)
        
        return tasks
    
    async def _execute_single_tool_streaming(
        self,
        tool_name: str,
        tool_call_id: str,
        validated_args: Dict[str, Any],
        chunk_queue: Queue[Optional[Dict[str, Any]]],
        execution_context: Dict[str, Any]
    ) -> None:
        """
        Execute a single tool and put results on the chunk queue.
        
        Args:
            tool_name: Name of the tool to execute
            tool_call_id: ID of the tool call
            validated_args: Validated tool arguments
            chunk_queue: Queue for streaming results
            execution_context: Execution context dictionary
        """
        # Extract and validate required fields
        execution_id = execution_context.get("execution_id")
        if not execution_id:
            self.logger.error(f"Missing required execution_id in context when executing tool {tool_name}")
            # Return a proper error to the frontend instead of hanging
            error_message = f"Missing execution ID for tool {tool_name}. This is a system error."
            
            # Create a placeholder ID to allow error reporting to continue
            temp_id = f"emergency_tool_{uuid.uuid4().hex[:8]}"
            
            # Send error directly to the queue
            await self._safe_put_queue(chunk_queue, {
                "type": "error",
                "tool_call_id": tool_call_id,
                "name": tool_name,
                "error": {
                    "message": error_message,
                    "type": "SYSTEM_ERROR"
                },
                "execution_context": {
                    "execution_id": temp_id,
                    "tool_call_id": tool_call_id,
                    "tool_name": tool_name,
                    "callable_type": "tool",
                    "agent_name": self.agent_name
                }
            })
            
            # Always send sentinel to mark completion
            await self._safe_put_queue(chunk_queue, None)
            return  # Exit the function early

        tool_context = {
            "execution_id": execution_id,  # Will raise if missing
            "conversation_id": execution_context.get("conversation_id"),
            "message_id": execution_context.get("message_id"),
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "callable_type": "tool",
            "agent_name": execution_context.get("agent_name", self.agent_name)
        }
        
        try:
            # Get the tool icon from the tool instance
            tool_instance = self.tool_manager.get_tool(tool_name)
            tool_icon = None
            if tool_instance:
                tool_icon = tool_instance.icon

            # Check cache first
            cache_hit = False
            cached_entry = None
            try:
                # Calculate args hash
                args_hash = self._get_args_hash(validated_args)
                cache_key = f"tool:{tool_name}:{args_hash}"
                
                if cache_key in self._result_cache:
                    cache_hit = True
                    self._cache_hits.add(tool_call_id)
                    self.logger.debug(f"Cache HIT for tool '{tool_name}' (call_id: {tool_call_id})")
                    cached_entry = self._result_cache[cache_key]
                else:
                    self._cache_misses.add(tool_call_id)
                    self.logger.debug(f"Cache MISS for tool '{tool_name}' (call_id: {tool_call_id})")
            except Exception as cache_err:
                self.logger.warning(f"Cache lookup failed for tool '{tool_name}': {cache_err}")
            
            # Send start notification
            start_chunk = {
                "type": ChunkType.TOOL_START,
                "role": MessageRole.TOOL,
                "tool_call_id": tool_call_id,
                "name": tool_name,
                "arguments": validated_args,
                "content": None,
                "icon": tool_icon,
                "execution_context": tool_context,
            }
            await self._safe_put_queue(chunk_queue, start_chunk)
            
            end_chunk = None # Initialize end_chunk

            # Execute from cache or live
            if cache_hit and cached_entry:
                # Use cached result
                end_chunk = {
                    "type": ChunkType.TOOL_END,
                    "tool_call_id": tool_call_id,
                    "name": tool_name,
                    "content": cached_entry["serialized_result"],
                    "execution_context": tool_context,
                    "cached": True
                }
                # No on_tool_start/on_tool_end for cached results directly here
                # tool_executor isn't called.
            else:
                # Call the on_tool_start callback
                if self.on_tool_start:
                    self.on_tool_start(tool_name, tool_call_id, validated_args)
                
                # Execute the tool, passing conversation_id and parent_execution_id
                result = await self.tool_executor(
                    tool_name=tool_name,
                    validated_args=validated_args,
                    tool_call_id=tool_call_id,
                    conversation_id=tool_context.get("conversation_id"),
                    parent_execution_id=tool_context.get("execution_id")
                )
                
                # Extract from tuple: result_data (ToolResponse or AsyncGenerator), 
                # internal_tool_execution_id (from call_tracker), callable_type
                result_data, _, callable_type_from_tool = result
                tool_context["callable_type"] = callable_type_from_tool # Update tool_context

                if callable_type_from_tool == "sub_agent" and isinstance(result_data, AsyncGenerator):
                    sub_agent_final_content_parts = [] 
                    try:
                        async for sub_agent_chunk in result_data:
                            forward_chunk = sub_agent_chunk.copy()
                            forward_chunk["parent_execution_context"] = tool_context
                            await self._safe_put_queue(chunk_queue, forward_chunk)
                            if sub_agent_chunk.get("type") == "content" and \
                               sub_agent_chunk.get("role") == "assistant" and \
                               sub_agent_chunk.get("execution_context") and \
                               sub_agent_chunk["execution_context"].get("agent_name") == tool_name and \
                               not sub_agent_chunk["execution_context"].get("tool_name"):
                                if isinstance(sub_agent_chunk.get("content"), str):
                                    sub_agent_final_content_parts.append(sub_agent_chunk["content"])
                        
                        final_sub_agent_output = "".join(sub_agent_final_content_parts)
                        # MODIFICATION START: Content for sub-agent tool_end is now just the direct output string
                        end_chunk_content = final_sub_agent_output 
                        if not final_sub_agent_output: # Handle case where sub-agent yields no content
                            end_chunk_content = json.dumps({
                                "status": "success",
                                "type": "sub_agent_stream_completed_empty_output",
                                "message": f"Sub-agent {tool_name} completed its stream but yielded no direct textual output."
                            })
                        # MODIFICATION END

                        end_chunk = {
                            "type": ChunkType.TOOL_END,
                            "tool_call_id": tool_call_id,
                            "name": tool_name,
                            "content": end_chunk_content, # Use the direct output or empty message
                            "execution_context": tool_context,
                            "cached": False 
                        }
                    except Exception as e_sub_stream:
                        self.logger.error(f"Error processing sub-agent stream for {tool_name} ({tool_call_id}): {e_sub_stream}", exc_info=True)
                        error_info_content = json.dumps({"status": "error", "error": str(e_sub_stream), "type": "sub_agent_stream_error"})
                        await self._safe_put_queue(chunk_queue, create_error_chunk(
                            tool_call_id=tool_call_id,
                            error_message=f"Sub-agent stream processing error: {str(e_sub_stream)}",
                            name=tool_name,
                            execution_context=tool_context
                        ))
                        end_chunk = {
                            "type": ChunkType.TOOL_END,
                            "tool_call_id": tool_call_id,
                            "name": tool_name,
                            "content": error_info_content, # Error is still JSON
                            "execution_context": tool_context,
                            "has_error": True
                        }
                else: # Standard tool (ToolResponse) or non-streaming sub-agent
                    # result_data is a ToolResponse object in this case
                    tool_result_content = result_data.result if isinstance(result_data, ToolResponse) else result_data # Should be ToolResponse
                    serialized_tool_result = serialize_tool_result(tool_result_content)
                    
                    end_chunk = {
                        "type": ChunkType.TOOL_END,
                        "tool_call_id": tool_call_id,
                        "name": tool_name,
                        "content": serialized_tool_result,
                        "execution_context": tool_context,
                        # Heuristic for cached: if call_id on ToolResponse is None, it might be a sign it wasn't executed live
                        # However, BaseAgent.call_tool always assigns a call_id. This 'cached' flag might need refinement
                        # or rely on the 'cache_hit' flag from earlier. For now, assume not cached if executed live.
                        "cached": False 
                    }
                    if isinstance(result_data, ToolResponse) and result_data.error:
                        end_chunk["has_error"] = True
                        end_chunk["content"] = json.dumps({"error": result_data.error, "error_type": result_data.error_type})

                # Call the on_tool_end callback
                if self.on_tool_end:
                    # For sub-agent stream, result_data is the generator. Pass a summary.
                    # For others, result_data is ToolResponse.
                    on_end_payload = {"status": "sub_agent_stream_completed_or_errored"} if (callable_type_from_tool == "sub_agent" and isinstance(result_data, AsyncGenerator)) else result_data
                    self.on_tool_end(tool_name, tool_call_id, on_end_payload)
                
                # Store in cache if successful (standard tools, or sub-agents that returned a single ToolResponse)
                # And not a streaming sub-agent that just finished.
                if not (callable_type_from_tool == "sub_agent" and isinstance(result_data, AsyncGenerator)):
                    if isinstance(result_data, ToolResponse) and result_data.result is not None and result_data.error is None:
                        if not cache_hit: # Don't re-cache if it was a hit
                            try:
                                args_hash = self._get_args_hash(validated_args)
                                cache_key = f"tool:{tool_name}:{args_hash}"
                                self._result_cache[cache_key] = {
                                    "tool_name": tool_name,
                                    "tool_call_id": tool_call_id, 
                                    "args": validated_args,
                                    "result": result_data.result, # Store the actual result from ToolResponse
                                    "serialized_result": end_chunk["content"], # Store the serialized form used in end_chunk
                                    "timestamp": datetime.utcnow().isoformat(),
                                    "metadata": {}
                                }
                            except Exception as cache_store_err:
                                self.logger.warning(f"Failed to cache result for tool '{tool_name}': {cache_store_err}")
            
            # Send the determined end_chunk
            if end_chunk: # Ensure end_chunk is defined
                await self._safe_put_queue(chunk_queue, end_chunk)
            else: # Should not happen if logic is correct
                self.logger.error(f"end_chunk was not defined for tool {tool_name} ({tool_call_id})")
    
            # Simple LRU-like behavior by checking size
            if len(self._result_cache) >= self._MAX_CACHE_SIZE:
                self._purge_oldest_cache_entries() # Default purge count if not specified
    
        except Exception as e:
            # Handle tool execution error (errors arising before or outside specific tool_executor logic)
            self.logger.error(f"Unhandled error in _execute_single_tool_streaming for {tool_name} ({tool_call_id}): {e}", exc_info=True)
            await self._handle_tool_error( # _handle_tool_error sends start, error, and end chunks
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                error=str(e),
                error_type=type(e).__name__,
                chunk_queue=chunk_queue,
                execution_context=tool_context, # Pass the already created tool_context
                validated_args=validated_args
            )
        finally:
            # Always send a sentinel value to signal completion of this tool's processing pipeline
            await self._safe_put_queue(chunk_queue, None)
    
    async def _handle_tool_error(
        self,
        tool_name: str,
        tool_call_id: str,
        error: str,
        error_type: str,
        chunk_queue: Queue[Optional[Dict[str, Any]]],
        execution_context: Dict[str, Any],
        validated_args: Optional[Dict[str, Any]] = None
    ) -> None:
        """
        Handle tool execution errors by creating and queuing error chunks.
        
        Args:
            tool_name: Name of the tool
            tool_call_id: ID of the tool call
            error: Error message
            error_type: Type of error
            chunk_queue: Queue for streaming results
            execution_context: Execution context dictionary
        """
        self.logger.error(f"Tool '{tool_name}' execution error: {error}")
        
        # Get the tool icon from the tool instance
        tool_instance = self.tool_manager.get_tool(tool_name)
        tool_icon = None
        if tool_instance:
            tool_icon = tool_instance.icon
        
        # First send a tool_start notification
        execution_id = execution_context.get("execution_id")
        if not execution_id:
            self.logger.error(f"Missing required execution_id in context when handling error for tool {tool_name}")
            raise ValueError(f"Missing required execution_id in execution context for tool error {tool_name}")

        error_tool_context = {
            "execution_id": execution_id,
            "conversation_id": execution_context.get("conversation_id"),
            "message_id": execution_context.get("message_id"),
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "callable_type": "tool",
            "agent_name": execution_context.get("agent_name", self.agent_name)
        }
        
        # Use empty dict if validated_args is None
        arguments = validated_args or {}
        
        # Use the same context for both chunks for consistency
        start_chunk = {
            "type": "tool_start",
            "tool_call_id": tool_call_id,
            "name": tool_name,
            "arguments": arguments,  # Include arguments
            "content": None,
            "icon": tool_icon,       # Include icon
            "execution_context": error_tool_context,
            "error_pending": True
        }
        
        # Create and queue error chunk
        error_chunk = create_error_chunk(
            tool_call_id=tool_call_id,
            error_message=error,
            name=tool_name,
            execution_context=execution_context
        )
        error_chunk["error"]["type"] = error_type
        
        await self._safe_put_queue(chunk_queue, start_chunk)
        
        # Send a tool_end with the error information for history tracking
        end_chunk = {
            "type": "tool_end",
            "tool_call_id": tool_call_id,
            "name": tool_name,
            "content": json.dumps({"error": error, "error_type": error_type}),
            "execution_context": error_tool_context,
            "has_error": True
        }
        await self._safe_put_queue(chunk_queue, end_chunk)
        
        # Always send sentinel to mark completion
        await self._safe_put_queue(chunk_queue, None)
    
    async def _execute_tools_non_streaming(
        self,
        tool_calls: Dict[str, Dict[str, Any]],
        execution_context: Dict[str, Any]
    ) -> List[ToolResponse]:
        """
        Execute tools synchronously for non-streaming mode.
        
        Args:
            tool_calls: Parsed tool calls from LLM
            execution_context: Execution context dictionary
            
        Returns:
            List of ToolResponse objects
        """
        results = []
        
        for tool_call_id, tool_info in tool_calls.items():
            tool_name = tool_info.get("name", "unknown_tool")
            
            # Validate the tool exists
            if not self.tool_manager.get_tool(tool_name):
                results.append(ToolResponse(
                    name=tool_name,
                    llm_tool_call_id=tool_call_id,
                    error=f"Tool '{tool_name}' not found",
                    error_type="ToolNotFoundError"
                ))
                continue
            
            # Parse and validate arguments
            try:
                args_str = tool_info.get("args_str", "{}")
                args = json.loads(args_str) if args_str else {}
                validated_args = self._validate_tool_args(tool_name, args)
            except (json.JSONDecodeError, ValidationError) as e:
                results.append(ToolResponse(
                    name=tool_name,
                    llm_tool_call_id=tool_call_id,
                    error=f"Invalid arguments: {str(e)}",
                    error_type=type(e).__name__
                ))
                continue
            
            # Execute the tool
            try:
                # Call the on_tool_start callback if provided
                if self.on_tool_start:
                    self.on_tool_start(tool_name, tool_call_id, validated_args)
                
                # Tool context for execution
                tool_context = {
                    "execution_id": execution_context.get("execution_id") or f"tool_{uuid.uuid4().hex[:8]}",
                    "conversation_id": execution_context.get("conversation_id"),
                    "message_id": execution_context.get("message_id"),
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    "callable_type": "tool",
                    "agent_name": execution_context.get("agent_name", self.agent_name)
                }
                
                # Execute the tool
                result = await self.tool_executor(
                    tool_name=tool_name,
                    validated_args=validated_args,
                    tool_call_id=tool_call_id
                )
                
                # Call the on_tool_end callback if provided
                if self.on_tool_end:
                    self.on_tool_end(tool_name, tool_call_id, result)
                
                # Create successful response
                results.append(ToolResponse(
                    name=tool_name,
                    result=result,
                    llm_tool_call_id=tool_call_id
                ))
                
            except Exception as e:
                self.logger.error(f"Tool '{tool_name}' execution error: {e}", exc_info=True)
                results.append(ToolResponse(
                    name=tool_name,
                    llm_tool_call_id=tool_call_id,
                    error=str(e),
                    error_type=type(e).__name__
                ))
        
        return results
    
    # Utility methods
    
    def _prepare_history(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Prepare history by ensuring system prompt is present.
        
        Args:
            history: Raw conversation history
            
        Returns:
            Formatted history with system prompt
        """
        updated_history = list(history) if history else []
        
        # Ensure system prompt is present
        if not any(msg.get("role") == "system" for msg in updated_history):
            updated_history.insert(0, {"role": "system", "content": self.system_prompt})
        
        return updated_history
    
    def _create_execution_context(self, **kwargs) -> Dict[str, Any]:
        """
        Create execution context dictionary with standard fields.
        """
        # Validate execution_id is present instead of creating one
        if "execution_id" not in kwargs and "run_id" not in kwargs:
            self.logger.warning("No execution_id or run_id provided to create_execution_context")
        
        context = {
            "timestamp": datetime.utcnow().isoformat(),
            "agent_name": self.agent_name,
            "agent_id": self.agent_id
        }
        
        # Add any additional context
        context.update(kwargs)
        
        return context
    
    def _validate_tool_args(self, tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Validate tool arguments against its schema.
        
        Args:
            tool_name: Name of the tool
            args: Arguments to validate
            
        Returns:
            Validated arguments
            
        Raises:
            ValidationError: If arguments don't match the schema
            ValueError: If the tool doesn't exist or other validation fails
        """
        tool = self.tool_manager.get_tool(tool_name)
        if not tool:
            raise ValueError(f"Tool '{tool_name}' not found")
        
        if hasattr(tool, 'args_schema') and tool.args_schema:
            # Use Pydantic validation
            validated_model = tool.args_schema.model_validate(args)
            return validated_model.model_dump()
        
        # No schema, return args as-is
        return args
    
    def _parse_tool_calls(self, openai_tool_calls: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """
        Parse OpenAI tool calls into a more usable format.
        
        Args:
            openai_tool_calls: Raw tool calls from OpenAI
            
        Returns:
            Dictionary of tool calls indexed by ID
        """
        if not openai_tool_calls:
            return {}
        
        parsed_calls = {}
        for tc in openai_tool_calls:
            if not hasattr(tc, 'id') or not hasattr(tc, 'function'):
                continue
                
            # Use the original ID without modifying it
            parsed_calls[tc.id] = {
                "name": tc.function.name,
                "args_str": tc.function.arguments
            }
        
        return parsed_calls
    
    async def _safe_put_queue(self, queue: Queue, item: Any) -> None:
        """
        Safely put an item in the queue with exception handling.
        
        Args:
            queue: Queue to put item in
            item: Item to put in queue
        """
        try:
            await queue.put(item)
        except Exception as e:
            self.logger.error(f"Error putting item in queue: {e}", exc_info=True)
    
    def _get_args_hash(self, args: Dict[str, Any]) -> str:
        """Create a stable hash for the arguments"""
        try:
            # Convert to sorted json string for stable hash
            args_str = json.dumps(args, sort_keys=True)
            return str(hash(args_str))
        except:
            # Fallback for non-serializable arguments
            return str(hash(str(args)))
    
    def _purge_oldest_cache_entries(self, count: Optional[int] = None) -> None:
        """Remove oldest cache entries to prevent unlimited growth."""
        # If count is provided, use it, otherwise calculate based on percentage
        # Ensure float division for percentage calculation
        purge_count = count if count is not None else int(self._MAX_CACHE_SIZE * (self.CACHE_PURGE_PERCENTAGE / 100.0))
        
        # Skip if cache is less than half full or purge_count is zero
        if len(self._result_cache) < self._MAX_CACHE_SIZE / 2 or purge_count == 0:
            return
        
        oldest_keys = sorted(
            self._result_cache.keys(),
            key=lambda k: self._result_cache[k].get("timestamp", "")
        )[:purge_count]
        for key in oldest_keys:
            del self._result_cache[key]

    async def _process_streaming_queue(
        self, 
        queue: Queue[Optional[Dict[str, Any]]],
        expected_task_count: int
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Process a queue of streaming chunks, forwarding them to the client.
        
        Args:
            queue: Queue of chunks
            expected_task_count: Number of tasks that will send to the queue
            
        Yields:
            Chunks from the queue
        """
        sentinel_count = 0
        processed_data_chunks_count = 0 

        self.logger.debug(f"Starting _process_streaming_queue, expecting {expected_task_count} sentinels.")

        # Loop while not all tasks have signaled completion OR there are still items in the queue
        # This ensures we drain the queue even if sentinels arrive early but data is still pending.
        while sentinel_count < expected_task_count or not queue.empty():
            try:
                # Wait for an item. If all sentinels are received and queue is empty,
                # this will eventually timeout or the loop condition will break it.
                # Add a slightly shorter timeout for get() if all sentinels are in, to drain faster.
                get_timeout = self.QUEUE_TIMEOUT if sentinel_count < expected_task_count else 1.0 
                
                item = await asyncio.wait_for(queue.get(), timeout=get_timeout)
                queue.task_done()

                if item is None: # This is a sentinel
                    sentinel_count += 1
                    self.logger.debug(f"Received sentinel ({sentinel_count}/{expected_task_count}).")
                else: 
                    processed_data_chunks_count +=1
                    yield item
            
            except asyncio.TimeoutError:
                # This timeout means the queue was empty for `get_timeout` seconds.
                # If all sentinels have been received, we can break.
                if sentinel_count >= expected_task_count:
                    self.logger.debug(f"Queue processing timed out after all {expected_task_count} sentinels received and queue was empty.")
                    break
                else:
                    # Not all sentinels received, but queue is empty for a while. This might be an issue.
                    self.logger.warning(f"Queue processing timed out waiting for items/sentinels. Sentinels: {sentinel_count}/{expected_task_count}.")
                    # Yielding a status chunk here can be useful for the client to know something is slow.
                    yield {
                        "type": ChunkType.STATUS.value if hasattr(ChunkType, 'STATUS') else "status",
                        "content": "Processing is taking longer than expected.",
                        "role": MessageRole.SYSTEM.value, # Or MessageRole.ASSISTANT if preferred for client handling
                        "level": "warning"
                    }
                    # Continue to wait for other sentinels, don't break immediately on timeout
                    # unless it's a very long overall timeout for the whole operation.
            
            except Exception as e:
                self.logger.error(f"Error processing queue item in _process_streaming_queue: {e}", exc_info=True)
                yield create_error_chunk(
                    error_message=f"Queue processing error: {str(e)}",
                    error_type="QUEUE_PROCESSING_ERROR"
                )
                break 
        
        self.logger.debug(f"Finished _process_streaming_queue. Sentinels: {sentinel_count}/{expected_task_count}. Processed data chunks: {processed_data_chunks_count}.")