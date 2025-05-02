# agent-server/framework/conversation_manager.py
import asyncio
import json
import uuid
from asyncio import Queue
from typing import TYPE_CHECKING, Any, AsyncGenerator, Dict, List, Optional, Union, Tuple

# Framework imports
from .enhanced_logger import get_logger, LogEventType, conversation_id_var, message_id_var, call_id_var
from .openai_utils import convert_to_openai_messages, create_error_chunk
from .utils.serialization import serialize_tool_result
from .models import AgentResponse, ToolResponse
from .request_tracer import tracer
from prompts import get_system_prompt
# Import the new processor class
from .stream_processor import SubAgentStreamProcessor

# Type checking to avoid circular import for BaseAgent hint
if TYPE_CHECKING:
    from .base_agent import BaseAgent

from collections.abc import AsyncGenerator as AsyncGeneratorABC
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
from openai.types.chat import ChatCompletionMessageToolCall


logger = get_logger() # Get the shared enhanced logger

# Constants
MAX_DEPTH = 5

class ConversationManager:
    """Manages the execution flow of an agent's conversation."""

    def __init__(self, agent: 'BaseAgent'):
        """
        Initializes the ConversationManager.

        Args:
            agent: The BaseAgent instance this manager is serving.
        """
        self.agent = agent
        self.logger = logger

    # --- Phase 3: General Improvements Helpers ---

    def _create_execution_context(
        self,
        master_agent_name: str,
        master_agent_call_id: str,
        chunk_type: str, # e.g., 'content', 'tool_start', 'error', 'sub_agent_raw_chunk'
        # --- Allow optional input context to merge/preserve ---
        existing_context: Optional[Dict[str, Any]] = None,
        # --- Explicit parameters still override or add ---
        tool_name: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        execution_call_id: Optional[str] = None,
        callable_type: Optional[str] = None,
        error_origin: Optional[str] = None,
        # --- Sub-agent context (often passed via existing_context now) ---
        sub_agent_name: Optional[str] = None,
        sub_agent_call_id: Optional[str] = None,
        parent_agent_name: Optional[str] = None,
        parent_tool_call_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Creates a standardized execution_context dictionary for chunks, preserving relevant existing context."""

        # Start with base master agent context
        context = {
            "agent_name": master_agent_name,
            "agent_call_id": master_agent_call_id,
        }

        # If existing context is provided (e.g., from a forwarded chunk), merge it first.
        # This preserves fields like parent_tool_call_id if they were already set.
        if existing_context:
            context.update(existing_context)
            # Ensure master agent info isn't accidentally overwritten if it wasn't in existing
            if "agent_name" not in existing_context or context["agent_name"] == master_agent_name:
                 context["agent_name"] = master_agent_name # Default/reset to master if needed
            if "agent_call_id" not in existing_context:
                 context["agent_call_id"] = master_agent_call_id

        # Now, apply explicit overrides/additions passed directly to the function
        # These take precedence over existing_context for these specific fields.
        if tool_name: context["tool_name"] = tool_name
        if tool_call_id: context["tool_call_id"] = tool_call_id # LLM's ID for the specific call
        if execution_call_id: context["execution_call_id"] = execution_call_id # Specific run ID
        if callable_type: context["callable_type"] = callable_type
        if error_origin: context["error_origin"] = error_origin

        # Apply sub-agent overrides if explicitly provided (might refine existing_context)
        if sub_agent_name: context["agent_name"] = sub_agent_name # Override agent_name
        if sub_agent_call_id: context["agent_call_id"] = sub_agent_call_id # Override agent_call_id
        if parent_agent_name: context["parent_agent_name"] = parent_agent_name
        if parent_tool_call_id: context["parent_tool_call_id"] = parent_tool_call_id

        # Refine callable_type based on chunk_type if not explicitly provided OR still 'unknown'
        current_callable_type = context.get("callable_type")
        if not current_callable_type or current_callable_type == 'unknown':
            if chunk_type == "content": deduced_type = "llm_content"
            elif chunk_type == "tool_start": deduced_type = "tool" # Placeholder
            elif chunk_type == "tool_end": deduced_type = "tool" # Placeholder
            elif chunk_type == "error": deduced_type = "unknown" # Placeholder
            else: deduced_type = 'unknown'
            # Only update if we deduced something more specific than 'unknown'
            if deduced_type != 'unknown':
                context["callable_type"] = deduced_type
        # Ensure callable_type is set if still missing (shouldn't happen often)
        if "callable_type" not in context:
             context["callable_type"] = 'unknown'


        # Clean up None values before returning
        return {k: v for k, v in context.items() if v is not None}


    # --- Phase 1 & 2 Helpers ---

    async def _execute_tool_or_sub_agent(
        self,
        tool_id: str,
        tool_name: str,
        tool_args_str: str,
        queue: Queue,
        conversation_id: str,
        master_agent_call_id: str,
        active_stream_iterators: Dict[str, Tuple[asyncio.Task, str]]
    ):
        """Executes a tool or sub-agent, launching SubAgentStreamProcessor for streams."""
        master_agent_name = self.agent.name
        execution_call_id: Optional[str] = None
        callable_type: Optional[str] = None
        args: Optional[Dict | str] = None # Store parsed args or raw string

        try:
            # Parse args early to include them in the start chunk
            try:
                args = json.loads(tool_args_str) if tool_args_str else {}
            except json.JSONDecodeError as json_e:
                 self.logger.warning(f"JSON decode error for tool {tool_name} args before execution (ID: {tool_id}): {json_e}. Will send raw string in start chunk.")
                 args = tool_args_str # Keep the raw string if parsing fails

            tool_call_result, execution_call_id, callable_type = await self.agent.call_tool(
                tool_name=tool_name, tool_call_id=tool_id,
                conversation_id=conversation_id, stream=True, **(args if isinstance(args, dict) else {}) # Only pass dict args here
            )

            start_chunk_context = self._create_execution_context(
                 master_agent_name=master_agent_name, master_agent_call_id=master_agent_call_id,
                 chunk_type="tool_start", tool_name=tool_name, tool_call_id=tool_id,
                 execution_call_id=execution_call_id, callable_type=callable_type
            )
            # Add parsed arguments (or raw string) to the start chunk
            start_chunk = {
                "type": "tool_start",
                "role": "tool",
                "tool_call_id": tool_id,
                "name": tool_name,
                "arguments": args, # Add the arguments here
                "content": "",
                "execution_context": start_chunk_context
            }
            await queue.put(start_chunk)

            if isinstance(tool_call_result, AsyncGeneratorABC):
                 self.logger.debug(f"Creating SubAgentStreamProcessor for {tool_name} (ID: {tool_id}, ExecID: {execution_call_id})")
                 processor = SubAgentStreamProcessor(
                     parent_tool_call_id=tool_id,
                     sub_agent_name=tool_name,
                     sub_agent_call_id=execution_call_id,
                     master_agent_name=master_agent_name,
                     master_agent_call_id=master_agent_call_id,
                     agent_call_tracker=self.agent.call_tracker,
                     context_creator=self._create_execution_context,
                     queue=queue
                 )
                 iterator_task = asyncio.create_task(
                     processor.process_stream( gen=tool_call_result )
                 )
                 active_stream_iterators[tool_id] = (iterator_task, execution_call_id)
            elif isinstance(tool_call_result, ToolResponse):
                 self.logger.debug(f"Processing direct ToolResponse for {tool_name} (ID: {tool_id}, ExecID: {execution_call_id})")
                 end_chunk_context = self._create_execution_context(
                     master_agent_name=master_agent_name, master_agent_call_id=master_agent_call_id,
                     chunk_type="tool_end" if not tool_call_result.error else "error",
                     tool_name=tool_name, tool_call_id=tool_id,
                     execution_call_id=execution_call_id, callable_type=callable_type
                 )
                 if tool_call_result.error:
                     self.logger.warning(f"Tool/Sub-agent {tool_name} (ID: {tool_id}) returned error directly: {tool_call_result.error_type} - {tool_call_result.error}")
                     error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=tool_call_result.error)
                     error_chunk["name"] = tool_name
                     error_chunk["error"]["type"] = tool_call_result.error_type
                     error_chunk["execution_context"] = end_chunk_context
                     await queue.put(error_chunk)
                 else:
                     self.logger.debug(f"Tool/Sub-agent {tool_name} (ID: {tool_id}) returned result directly.")
                     result_chunk = {"type": "tool_end", "role": "tool", "tool_call_id": tool_id, "name": tool_name, "content": serialize_tool_result(tool_call_result, tool_name), "execution_context": end_chunk_context}
                     await queue.put(result_chunk)
                 await queue.put(None)
            else: raise TypeError(f"Unexpected result type from call_tool for '{tool_name}': {type(tool_call_result)}")

        except json.JSONDecodeError as e:
            # This block now primarily handles errors if args were needed *before* call_tool
            # but parsing failed *after* the start chunk was already sent.
            # Or if parsing was deferred and failed here. We already logged a warning above.
            self.logger.error(f"JSON decode error encountered during execution setup for tool {tool_name} (ID: {tool_id}): {e}")
            err_msg = f"Invalid JSON arguments: {e}"; error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=err_msg)
            error_context = self._create_execution_context(
                 master_agent_name=master_agent_name, master_agent_call_id=master_agent_call_id,
                 chunk_type="error", tool_name=tool_name, tool_call_id=tool_id,
                 callable_type='unknown', error_origin="json_decode"
            )
            error_chunk["name"] = tool_name
            error_chunk["error"]["type"] = "JSON_DECODE_ERROR"
            error_chunk["execution_context"] = error_context
            await queue.put(error_chunk)
            await queue.put(None)
        except Exception as e:
            self.logger.error(f"Error executing or setting up tool {tool_name} (ID: {tool_id}): {e}", exc_info=True)
            err_msg = f"Failed setup or execution for {tool_name}: {e}"; error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=err_msg)
            error_context = self._create_execution_context(
                master_agent_name=master_agent_name, master_agent_call_id=master_agent_call_id,
                chunk_type="error", tool_name=tool_name, tool_call_id=tool_id,
                execution_call_id=execution_call_id, callable_type=callable_type or 'unknown',
                error_origin="execution_setup"
            )
            error_chunk["name"] = tool_name
            error_chunk["error"]["type"] = "EXECUTION_SETUP_ERROR" # Or derive from exception type?
            error_chunk["execution_context"] = error_context
            await queue.put(error_chunk)
            if execution_call_id and execution_call_id in self.agent.call_tracker.active_calls:
                 self.agent.call_tracker.end_call(call_id=execution_call_id, error=err_msg)
            if tool_id not in active_stream_iterators: # Only add if SP task wasn't successfully tracked
                 await queue.put(None)
            return

    # --- Phase 2: Refactored run_streaming loop helpers ---

    async def _process_llm_turn(
        self,
        messages: List[Dict[str, Any]],
        log_context: Dict[str, str],
        master_agent_name: str,
        master_agent_call_id: str,
        chunk_queue: Queue
    ) -> Tuple[str, Dict[str, Dict], Optional[str], Dict[str, str]]:
        """
        Handles a single turn of LLM interaction: streaming, processing chunks, parsing tool calls.

        Returns:
            A tuple containing:
            - llm_response_content: The aggregated text content from the LLM.
            - tool_calls_this_turn: Successfully parsed tool calls {tool_id: {name:..., args_str:...}}.
            - finish_reason: The LLM's finish reason.
            - results_for_history: Dictionary containing parsing errors for history.
        """
        llm_response_content = ""
        tool_calls_this_turn: Dict[str, Dict] = {}
        pending_tool_calls = {} # Buffer for assembling tool calls from deltas
        results_for_history: Dict[str, str] = {} # Store parsing errors immediately
        finish_reason: Optional[str] = None

        try:
            openai_tools = self.agent.tool_manager.get_openai_tools()
            # Assume messages already has system prompt from run_streaming entry point
            openai_messages = convert_to_openai_messages(messages)

            stream = self.agent.llm_service.create_stream(
                messages=openai_messages,
                model=self.agent.llm_config.get("model"),
                temperature=self.agent.llm_config.get("temperature", 0.7),
                tools=openai_tools,
                tool_choice="auto" if openai_tools else None
            )
            index_to_id_map = {}
            self.logger.debug("Starting LLM stream processing...")
            async for chunk in stream:
                if not isinstance(chunk, ChatCompletionChunk) or not chunk.choices: continue
                delta = chunk.choices[0].delta
                current_finish_reason = chunk.choices[0].finish_reason # Capture finish reason from chunk

                if delta.content:
                    llm_response_content += delta.content
                    content_chunk = {"type": "content", "role": "assistant", "content": delta.content}
                    content_chunk["execution_context"] = self._create_execution_context(
                        master_agent_name=master_agent_name, master_agent_call_id=master_agent_call_id,
                        chunk_type="content", callable_type="llm_content"
                    )
                    await chunk_queue.put(content_chunk)

                if delta.tool_calls:
                    for tool_call_chunk in delta.tool_calls:
                        chunk_index=getattr(tool_call_chunk, 'index', None); chunk_id=tool_call_chunk.id; chunk_func=tool_call_chunk.function
                        if chunk_index is not None and not chunk_id and chunk_index in index_to_id_map: chunk_id = index_to_id_map[chunk_index]
                        if chunk_id and chunk_index is not None: index_to_id_map[chunk_index] = chunk_id
                        if not chunk_id:
                            self.logger.warning("Tool call chunk missing ID, skipping.", data={"chunk": tool_call_chunk.model_dump_json()})
                            continue
                        if chunk_id not in pending_tool_calls: pending_tool_calls[chunk_id] = {"name": None, "args_chunks": [], "is_name_complete": False}
                        tool_call_data = pending_tool_calls[chunk_id]
                        if chunk_func and chunk_func.name and not tool_call_data["is_name_complete"]:
                            tool_call_data["name"] = chunk_func.name; tool_call_data["is_name_complete"] = True
                            self.logger.debug(f"LLM requesting tool: {chunk_func.name} (ID: {chunk_id})")
                        if chunk_func and chunk_func.arguments:
                            tool_call_data["args_chunks"].append(chunk_func.arguments)

                if current_finish_reason:
                    finish_reason = current_finish_reason # Store the final finish reason
                    with self.logger.with_context(**log_context): self.logger.info(f"LLM stream finished.", data={"finish_reason": finish_reason})
                    if finish_reason == "tool_calls":
                        # Finalize parsing of tool calls from buffered chunks
                        for tool_id, tool_data in pending_tool_calls.items():
                            if tool_data.get("name"):
                                tool_calls_this_turn[tool_id] = {
                                    "name": tool_data["name"],
                                    "args_str": "".join(tool_data.get("args_chunks", []))
                                }
                            else:
                                 self.logger.warning(f"LLM finished with tool call intent for ID {tool_id}, but tool name was missing.")
                                 missing_name_err = f"Tool name missing in LLM response for tool_call_id {tool_id}"
                                 error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=missing_name_err)
                                 error_chunk["execution_context"] = self._create_execution_context(
                                     master_agent_name=master_agent_name, master_agent_call_id=master_agent_call_id,
                                     chunk_type="error", tool_call_id=tool_id, callable_type="unknown",
                                     error_origin="llm_stream_parsing"
                                 )
                                 error_chunk["name"] = "unknown_tool"
                                 await chunk_queue.put(error_chunk)
                                 results_for_history[tool_id] = json.dumps({"error": missing_name_err, "error_type": "STREAM_ERROR"})
                                 await chunk_queue.put(None) # Send sentinel for this error path
                    # Break from LLM stream processing loop once finished
                    break
            self.logger.debug("Finished LLM stream processing loop.")

        except Exception as e:
            # Handle errors during the LLM call itself
            with self.logger.with_context(**log_context): self.logger.error(f"Error during LLM stream processing: {str(e)}", exc_info=True)
            error_chunk = create_error_chunk(error_message=f"Error processing LLM stream: {str(e)}")
            error_context = self._create_execution_context(
                master_agent_name=master_agent_name, master_agent_call_id=master_agent_call_id,
                chunk_type="error", error_origin="llm_stream"
            )
            await chunk_queue.put(error_chunk)
            # Propagate exception to stop the current turn
            raise e

        # Return parsed content, valid tool calls, finish reason, and any parsing errors
        return llm_response_content, tool_calls_this_turn, finish_reason, results_for_history

    def _append_assistant_message_to_history(
        self,
        messages: List[Dict[str, Any]],
        llm_response_content: str,
        tool_calls_this_turn: Dict[str, Dict]
    ):
        """Appends the assistant's message (content and tool calls) to the history."""
        assistant_message = {"role": "assistant", "content": llm_response_content or None}
        if tool_calls_this_turn:
            assistant_message["tool_calls"] = [
                {"id": t_id, "type": "function", "function": {"name": t_info["name"], "arguments": t_info["args_str"]}}
                for t_id, t_info in tool_calls_this_turn.items()
            ]
        # Only append if there's content or tool calls to avoid empty assistant messages
        if assistant_message["content"] or assistant_message.get("tool_calls"):
            messages.append(assistant_message)
            self.logger.debug("Appended assistant message to history.", data={"has_content": bool(assistant_message["content"]), "num_tool_calls": len(assistant_message.get("tool_calls", []))})


    async def _launch_tool_tasks(
        self,
        tool_calls_this_turn: Dict[str, Dict],
        chunk_queue: Queue,
        conversation_id: str,
        master_agent_call_id: str,
        active_stream_iterators_this_turn: Dict[str, Tuple[asyncio.Task, str]],
        background_tasks_this_turn: set
    ) -> int:
        """Launches execution tasks for parsed tool calls."""
        num_tasks_launched = 0
        if tool_calls_this_turn:
            self.logger.debug(f"Attempting to launch {len(tool_calls_this_turn)} tool execution task(s): {list(tool_calls_this_turn.keys())}")
            for tool_id, tool_info in tool_calls_this_turn.items():
                tool_name = tool_info.get("name")
                tool_args_str = tool_info.get("args_str", "{}")
                if not tool_name: # Should not happen if _process_llm_turn filters correctly
                    self.logger.error(f"Internal error: Tool call {tool_id} reached execution phase without a name.")
                    continue

                self.logger.debug(f"Creating task for tool: {tool_name} (ID: {tool_id})")
                task = asyncio.create_task(self._execute_tool_or_sub_agent(
                    tool_id=tool_id,
                    tool_name=tool_name,
                    tool_args_str=tool_args_str,
                    queue=chunk_queue,
                    conversation_id=conversation_id,
                    master_agent_call_id=master_agent_call_id,
                    active_stream_iterators=active_stream_iterators_this_turn
                ))
                background_tasks_this_turn.add(task)
                task.add_done_callback(background_tasks_this_turn.discard)
                num_tasks_launched += 1
            self.logger.debug(f"Successfully created {num_tasks_launched} tool execution task(s).")
        else:
            self.logger.debug("No valid tool calls to launch tasks for this turn.")
        return num_tasks_launched

    async def _process_execution_queue(
        self,
        chunk_queue: Queue,
        expected_sentinels: int,
        ids_requiring_history: set,
        results_for_history_this_turn: Dict[str, str]
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Processes chunks from the execution queue using a simplified loop structure,
        yielding them, counting sentinels, and populating results_for_history.
        """
        finished_sentinels = 0
        self.logger.debug(f"Starting queue processing. Expecting {expected_sentinels} sentinel(s). Initial queue size: {chunk_queue.qsize()}")
        queue_processing_start_time = asyncio.get_event_loop().time()
        MAX_QUEUE_WAIT_PER_TOOL = 30.0
        # Set a minimum total wait time, increasing if many tools are expected
        MAX_TOTAL_QUEUE_WAIT = max(60.0, expected_sentinels * MAX_QUEUE_WAIT_PER_TOOL)

        while True: # Use a simple loop condition, break explicitly
            try:
                # Check termination condition *before* waiting indefinitely
                if finished_sentinels >= expected_sentinels and chunk_queue.empty():
                    self.logger.debug("Queue processing loop exiting: All expected sentinels received and queue is empty.")
                    break

                elapsed_time = asyncio.get_event_loop().time() - queue_processing_start_time
                # Calculate remaining time for the wait_for timeout.
                remaining_time = max(0.1, MAX_TOTAL_QUEUE_WAIT - elapsed_time)

                chunk = await asyncio.wait_for(chunk_queue.get(), timeout=remaining_time)

                if chunk is None:
                    finished_sentinels += 1
                    self.logger.debug(f"Received sentinel, {finished_sentinels}/{expected_sentinels} tools/streams finished reporting.")
                    # No need for extra break checks here, the check at the start of the loop handles it.
                else:
                    # --- Process the chunk (same logic as before) ---
                    chunk_type = chunk.get("type")
                    tool_call_id = chunk.get("tool_call_id")
                    if tool_call_id and tool_call_id in ids_requiring_history:
                        if chunk_type == "tool_end":
                            self.logger.debug(f"Received tool_end for {tool_call_id}. Storing result.")
                            results_for_history_this_turn[tool_call_id] = chunk.get("content", json.dumps({"error": "Missing content in tool_end chunk", "error_type": "INTERNAL_CHUNK_ERROR"}))
                        elif chunk_type == "error":
                             self.logger.debug(f"Received error chunk for {tool_call_id}. Storing error.")
                             error_payload = chunk.get("error", {"message": "Unknown error occurred"})
                             results_for_history_this_turn[tool_call_id] = json.dumps({
                                 "error": error_payload.get("message", "Unknown error"),
                                 "error_type": error_payload.get("type", "PROCESSING_ERROR")
                             })
                    # --- End chunk processing ---
                    yield chunk

                chunk_queue.task_done() # Mark the item (chunk or sentinel) as processed

                # Check termination condition again *after* processing item, as the queue might have become empty
                if finished_sentinels >= expected_sentinels and chunk_queue.empty():
                    self.logger.debug("Queue processing loop exiting: All expected sentinels received and queue became empty after processing item.")
                    break

            except asyncio.TimeoutError:
                if finished_sentinels < expected_sentinels:
                    self.logger.warning(f"Queue processing timed out after {MAX_TOTAL_QUEUE_WAIT:.1f}s waiting for next item. Received {finished_sentinels}/{expected_sentinels} sentinels. Queue size: {chunk_queue.qsize()}. Breaking queue loop.")
                else:
                    # This might happen if expected_sentinels was 0 and the queue wasn't processed fast enough,
                    # or if the last sentinel arrived but the queue didn't empty before the timeout.
                    self.logger.warning(f"Queue processing timed out after {MAX_TOTAL_QUEUE_WAIT:.1f}s. All {expected_sentinels} expected sentinels were received OR 0 were expected. Breaking queue loop.")
                break # Exit loop on timeout

            except Exception as queue_e:
                self.logger.error(f"Exception during queue processing: {queue_e}", exc_info=True)
                break # Exit loop on other exceptions

        # Final log remains the same
        if finished_sentinels < expected_sentinels:
            self.logger.warning(f"Queue processing finished, but only received {finished_sentinels}/{expected_sentinels} expected sentinels.")
        else:
            self.logger.debug(f"Finished processing queue. Received all {expected_sentinels} expected sentinels.")
        # No need to return sentinel count, the caller (run_streaming) handles yielding

    def _append_tool_results_to_history(
        self,
        messages: List[Dict[str, Any]],
        ids_requiring_history: set,
        results_for_history: Dict[str, str],
        tool_calls_this_turn: Dict[str, Dict] # Needed to get tool names for logging
    ):
        """Appends tool results (or errors) to the message history."""
        if not ids_requiring_history:
            return

        self.logger.debug(f"Appending tool results to message history for {len(ids_requiring_history)} tool call IDs.")
        for tool_id in ids_requiring_history:
            tool_name = tool_calls_this_turn.get(tool_id, {}).get("name", "unknown_tool") # Get name if available (for parsed calls)
            if tool_id in results_for_history:
                result_content = results_for_history[tool_id]
                messages.append({"role": "tool", "tool_call_id": tool_id, "content": result_content})
                # Log success/failure based on parsing result_content
                try:
                    result_dict = json.loads(result_content)
                    if "error" in result_dict:
                         self.logger.info(f"Tool call {tool_id} ({tool_name}) reported an error: {result_dict.get('error_type')}", data={"error_message": result_dict.get('error')})
                    else:
                         self.logger.debug(f"Tool call {tool_id} ({tool_name}) added success result to history.")
                except json.JSONDecodeError:
                    self.logger.warning(f"Could not parse result JSON for logging history (tool_id: {tool_id})", data={"result_content": result_content})
            else:
                 # This indicates an ID was marked as needing history (e.g., task launched)
                 # but its result wasn't recorded in results_for_history. Internal error.
                 self.logger.error(f"Result missing in history for tool_id {tool_id} ({tool_name}) after queue processing. This indicates an internal error.")
                 missing_result_content = json.dumps({"error": "Result processing failed internally.", "error_type": "INTERNAL_ERROR"})
                 messages.append({"role": "tool", "tool_call_id": tool_id, "content": missing_result_content})


    async def run_streaming(self, messages: List[Dict[str, Any]], log_context_ids: Dict[str, str], conversation_id: str) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Run a conversation with streaming responses using helper methods for each stage.
        """
        message_id = log_context_ids.get("message_id", f"msg_{uuid.uuid4().hex[:8]}")
        call_id = log_context_ids.get("call_id", f"run_{uuid.uuid4().hex[:8]}")

        cv_token_conv = conversation_id_var.set(conversation_id)
        cv_token_msg = message_id_var.set(message_id)
        cv_token_call = call_id_var.set(call_id)

        log_context = {
            "conversation_id": conversation_id,
            "message_id": message_id,
            "call_id": call_id,
            "agent": self.agent.name
        }
        depth = 0
        active_stream_iterators: Dict[str, Tuple[asyncio.Task, str]] = {} # Global tracking for final cancellation
        background_tasks = set() # Global tracking for final cancellation
        chunk_queue: Queue[Union[Dict, None]] = Queue()
        ids_requiring_history = set() # Define outside loop for finally block access

        stream_start = {"type": "stream_start", "role": "assistant"}
        yield stream_start
        self.logger.debug("Yielded stream_start")

        master_agent_name = self.agent.name
        master_agent_call_id = call_id

        try:
            with self.logger.with_context(**log_context):
                self.logger.info(f"Starting agent streaming conversation (depth {depth+1})")

            # Ensure system prompt is present initially
            if not any(m.get("role") == "system" for m in messages):
                messages.insert(0, {"role": "system", "content": self.agent.system_prompt})

            while depth < MAX_DEPTH:
                depth += 1
                self.logger.debug(f"Entering conversation depth {depth}")

                # Per-turn state initialization
                llm_response_content = ""
                tool_calls_this_turn: Dict[str, Dict] = {}
                finish_reason: Optional[str] = None
                results_for_history_this_turn: Dict[str, str] = {}
                ids_requiring_history = set() # Reset per turn
                active_stream_iterators_this_turn: Dict[str, Tuple[asyncio.Task, str]] = {}
                background_tasks_this_turn = set()

                try:
                    # --- Stage 1: Process LLM Turn ---
                    llm_response_content, tool_calls_this_turn, finish_reason, results_for_history_this_turn = await self._process_llm_turn(
                        messages=messages,
                        log_context=log_context,
                        master_agent_name=master_agent_name,
                        master_agent_call_id=master_agent_call_id,
                        chunk_queue=chunk_queue
                    )
                    results_for_history_this_turn.update(results_for_history_this_turn)
                    ids_requiring_history.update(results_for_history_this_turn.keys())

                except Exception as llm_e:
                    self.logger.error(f"Aborting depth {depth} due to LLM processing error: {llm_e}")
                    async for chunk in self._process_execution_queue(chunk_queue, len(results_for_history_this_turn), ids_requiring_history, results_for_history_this_turn):
                         yield chunk
                    break

                # --- Stage 2: Append Assistant Message to History ---
                self._append_assistant_message_to_history(
                    messages=messages,
                    llm_response_content=llm_response_content,
                    tool_calls_this_turn=tool_calls_this_turn
                )

                # --- Stage 3: Launch Tool Tasks ---
                num_tasks_launched = await self._launch_tool_tasks(
                    tool_calls_this_turn=tool_calls_this_turn,
                    chunk_queue=chunk_queue,
                    conversation_id=conversation_id,
                    master_agent_call_id=master_agent_call_id,
                    active_stream_iterators_this_turn=active_stream_iterators_this_turn,
                    background_tasks_this_turn=background_tasks_this_turn
                )
                ids_requiring_history.update(tool_calls_this_turn.keys())

                # --- Stage 4: Process Execution Queue ---
                expected_sentinels = num_tasks_launched + len(results_for_history_this_turn)
                async for chunk in self._process_execution_queue(chunk_queue, expected_sentinels, ids_requiring_history, results_for_history_this_turn):
                     yield chunk

                # Update global tracking dicts/sets
                background_tasks.update(background_tasks_this_turn)
                active_stream_iterators.update(active_stream_iterators_this_turn)

                # --- Stage 5: Append Tool Results to History ---
                self._append_tool_results_to_history(
                    messages=messages,
                    ids_requiring_history=ids_requiring_history,
                    results_for_history=results_for_history_this_turn,
                    tool_calls_this_turn=tool_calls_this_turn
                )

                # --- Stage 6: Loop Continuation/Break Logic ---
                if not tool_calls_this_turn and not ids_requiring_history:
                     # Log the actual finish reason for debugging if we break here.
                     self.logger.info(f"No tool calls parsed or history required this turn (LLM Finish Reason: {finish_reason}). Ending conversation loop at depth {depth}.")
                     break

                self.logger.info(f"Completed depth {depth}, continuing conversation as tools were called or errors occurred...")

            # --- End of while loop ---
            self.logger.debug("Exited main conversation loop.")

        except Exception as outer_e:
            self.logger.error(f"Unhandled error in streaming conversation loop: {outer_e}", exc_info=True)
            try:
                error_chunk = create_error_chunk(error_message=f"Conversation loop error: {outer_e}")
                error_chunk["execution_context"] = self._create_execution_context(
                    master_agent_name=master_agent_name, master_agent_call_id=master_agent_call_id,
                    chunk_type="error", error_origin="conversation_loop"
                )
                yield error_chunk
            except Exception as yield_e:
                self.logger.error(f"Failed to yield final error chunk after loop error: {yield_e}")
            return

        finally:
            self.logger.debug("Entering finally block of run_streaming.")
            # Check if loop exited due to MAX_DEPTH
            final_ids_requiring_history = ids_requiring_history # Capture state from last iteration
            if depth >= MAX_DEPTH:
                 self.logger.warning(f"Maximum conversation depth ({MAX_DEPTH}) reached.")
                 # Check if tools were attempted in the final turn
                 if final_ids_requiring_history:
                    try:
                        error_chunk = create_error_chunk(error_message=f"Maximum conversation depth ({MAX_DEPTH}) exceeded.")
                        error_chunk["execution_context"] = self._create_execution_context(
                             master_agent_name=master_agent_name, master_agent_call_id=master_agent_call_id,
                             chunk_type="error", error_origin="max_depth"
                        )
                        yield error_chunk
                    except Exception: self.logger.warning("Failed to yield max depth error chunk.")

            # --- Task Cancellation ---
            tasks_to_cancel: List[asyncio.Task] = []
            tasks_to_cancel.extend([task for task in background_tasks if task and not task.done()])
            processed_iterator_tasks = set()
            for iterator_task, exec_id in active_stream_iterators.values():
                if iterator_task and not iterator_task.done() and iterator_task not in processed_iterator_tasks:
                    tasks_to_cancel.append(iterator_task)
                    processed_iterator_tasks.add(iterator_task)

            if tasks_to_cancel:
                 unique_tasks_to_cancel = list(set(tasks_to_cancel))
                 self.logger.info(f"Attempting to cancel {len(unique_tasks_to_cancel)} lingering task(s)...")
                 for task in unique_tasks_to_cancel:
                     task.cancel()
                 try:
                     results = await asyncio.gather(*unique_tasks_to_cancel, return_exceptions=True)
                     cancelled_count = 0; error_count = 0
                     for result in results:
                          if isinstance(result, asyncio.CancelledError): cancelled_count += 1
                          elif isinstance(result, Exception):
                              error_count += 1; self.logger.warning(f"Exception during task cancellation gather: {result}")
                     self.logger.info(f"Lingering task cancellation gather complete. Cancelled: {cancelled_count}, Errors: {error_count}, Total: {len(results)}")
                 except Exception as gather_cancel_e:
                      self.logger.error(f"Error during gather for task cancellation: {gather_cancel_e}", exc_info=True)
            else:
                self.logger.debug("No lingering tasks found to cancel.")

            # --- Final Cleanup ---
            with self.logger.with_context(**log_context):
                 self.logger.info("Agent streaming response processing completed.", event=LogEventType.AGENT_END, data={"final_depth": depth})
            stream_end = {"type": "stream_end", "role": "assistant"}
            try:
                self.logger.debug("Yielding final stream_end chunk.")
                yield stream_end
            except Exception as final_yield_e:
                self.logger.warning(f"Could not yield stream_end chunk: {final_yield_e}")

            # Reset context vars
            conversation_id_var.reset(cv_token_conv)
            message_id_var.reset(cv_token_msg)
            call_id_var.reset(cv_token_call)
            self.logger.debug("Exiting finally block of run_streaming.")


    async def run_non_streaming(self, messages: List[Dict], log_context_ids: Dict[str, Any], conversation_id: str) -> AgentResponse:
        """
        Handles the conversation loop for non-streaming responses.
        """
        tool_results_history: List[ToolResponse] = []
        depth = 0
        log_context = log_context_ids
        final_content = "No response generated."
        message_id = log_context_ids.get("message_id", f"msg_{uuid.uuid4().hex[:8]}")
        call_id = log_context_ids.get("call_id", f"run_{uuid.uuid4().hex[:8]}")
        last_llm_message = None # Keep track of the last message from LLM

        # Set context vars for non-streaming run
        cv_token_conv = conversation_id_var.set(conversation_id)
        cv_token_msg = message_id_var.set(message_id)
        cv_token_call = call_id_var.set(call_id)

        with self.logger.with_context(**log_context):
            self.logger.info("Starting agent non-streaming conversation")

        try:
            # Ensure system prompt is present initially
            if not any(m.get("role") == "system" for m in messages):
                messages.insert(0, {"role": "system", "content": self.agent.system_prompt})

            while depth < MAX_DEPTH:
                depth += 1

                openai_tools = self.agent.tool_manager.get_openai_tools()
                openai_messages = convert_to_openai_messages(messages)

                try: # LLM Call block
                    self.logger.info(f"LLM request depth {depth} (non-streaming)", data={"num_tools": len(openai_tools)})
                    completion = await self.agent.llm_service.create_completion(
                        messages=openai_messages,
                        model=self.agent.llm_config.get("model"),
                        temperature=self.agent.llm_config.get("temperature", 0.2),
                        tools=openai_tools,
                        tool_choice="auto" if openai_tools else None
                    )
                    if not completion.choices:
                        raise ValueError("LLM completion response missing 'choices'.")
                    llm_message = completion.choices[0].message
                    last_llm_message = llm_message
                    usage_info = completion.usage.model_dump() if completion.usage else None
                    self.logger.debug("LLM completion received", data={"finish_reason": completion.choices[0].finish_reason, "usage": usage_info})
                except Exception as e:
                    self.logger.error(f"LLM communication error (non-streaming): {e}", exc_info=True)
                    return AgentResponse(
                        content=f"LLM communication error: {e}",
                        message_id=message_id,
                        conversation_id=conversation_id,
                        error=str(e), error_type=type(e).__name__,
                        tool_results=tool_results_history
                    )

                messages.append(llm_message.model_dump(exclude_unset=True))

                if not llm_message.tool_calls:
                    final_content = llm_message.content or "Completed without text response."
                    self.logger.info("LLM finished without tool calls.")
                    break

                self.logger.info(f"LLM requested {len(llm_message.tool_calls)} tool call(s).")

                current_turn_results, any_tool_succeeded, tool_call_creation_events = await self._execute_tools_non_streaming(
                    llm_message.tool_calls, conversation_id
                )
                tool_results_history.extend(current_turn_results)

                for tool_response in current_turn_results:
                    messages.append({"role": "tool", "tool_call_id": tool_response.parent_call_id, "content": serialize_tool_result(tool_response)})

                self.logger.info(f"Completed non-streaming depth {depth}. Any tool success: {any_tool_succeeded}. Continuing loop.")

            if depth >= MAX_DEPTH:
                if last_llm_message and last_llm_message.tool_calls:
                    self.logger.warning(f"Maximum conversation depth ({MAX_DEPTH}) reached in non-streaming mode.")
                    final_content = last_llm_message.content or "Maximum conversation depth reached."

            agent_response = AgentResponse(
                 content=final_content,
                 message_id=message_id,
                 tool_results=tool_results_history,
                 conversation_id=conversation_id,
                 error=None,
                 error_type=None
            )
            self.logger.info("Agent non-streaming conversation completed.", data={"final_content_length": len(final_content), "total_tool_calls": len(tool_results_history)})
            return agent_response

        except Exception as e:
            self.logger.error(f"Error in non-streaming conversation loop: {e}", exc_info=True)
            return AgentResponse(
                content=final_content,
                message_id=message_id,
                tool_results=tool_results_history,
                conversation_id=conversation_id,
                error=f"Conversation loop error: {e}", error_type=type(e).__name__
            )
        finally:
             conversation_id_var.reset(cv_token_conv)
             message_id_var.reset(cv_token_msg)
             call_id_var.reset(cv_token_call)
             self.logger.debug("Exiting non-streaming finally block.")


    async def _execute_tools_non_streaming(
        self,
        tool_calls: List[ChatCompletionMessageToolCall],
        conversation_id: str
    ) -> Tuple[List[ToolResponse], bool, List[Dict]]:
        """
        Helper to execute tools concurrently for non-streaming mode using asyncio.gather.
        """
        tasks = {}
        tool_call_details: Dict[str, Any] = {tc.id: tc for tc in tool_calls}
        results: List[ToolResponse] = []
        creation_events: List[Dict] = []
        tasks_creation_failed = False

        for tool_call in tool_calls:
            tool_name = tool_call.function.name
            tool_id = tool_call.id
            creation_events.append({"type": "tool_task_creation_start", "tool_name": tool_name, "tool_id": tool_id})
            try:
                args_str = tool_call.function.arguments
                try:
                    args = json.loads(args_str) if args_str else {}
                except json.JSONDecodeError as e:
                    tasks_creation_failed = True
                    err_msg = f"Invalid JSON arguments for tool '{tool_name}': {e}"
                    self.logger.error(err_msg)
                    error_resp = ToolResponse(name=tool_name, result=None, call_id=None, parent_call_id=tool_id, error=err_msg, error_type="JSON_DECODE_ERROR", conversation_id=conversation_id)
                    results.append(error_resp)
                    creation_events.append({"type": "error", "error_type": "JSON_DECODE_ERROR", "tool_name": tool_name, "tool_id": tool_id, "error": str(e)})
                    continue

                task = asyncio.create_task(self.agent.call_tool(
                    tool_name=tool_name, tool_call_id=tool_id,
                    conversation_id=conversation_id, stream=False, **args
                ))
                tasks[tool_id] = task
                self.logger.debug(f"Created non-streaming task for tool {tool_name} (ID: {tool_id})")

            except Exception as e:
                tasks_creation_failed = True
                err_msg = f"Failed to create task for {tool_name}: {e}"
                self.logger.error(err_msg, exc_info=True)
                error_resp = ToolResponse(name=tool_name, result=None, call_id=None, parent_call_id=tool_id, error=err_msg, error_type="TASK_CREATION_ERROR", conversation_id=conversation_id)
                results.append(error_resp)
                creation_events.append({"type": "error", "error_type": "TASK_CREATION_ERROR", "tool_name": tool_name, "tool_id": tool_id, "error": str(e)})

        if not tasks and tasks_creation_failed:
             self.logger.warning("No valid tool tasks created due to errors during creation/parsing.")
             creation_events.append({"type": "warning", "message": "No valid tool tasks created"})
             return results, False, creation_events

        any_tool_succeeded = False
        if tasks:
            self.logger.debug(f"Awaiting {len(tasks)} non-streaming tool task(s).")
            gather_results = await asyncio.gather(*tasks.values(), return_exceptions=True)
            self.logger.debug("Gather complete for non-streaming tasks.")

            for tool_id, gather_result in zip(tasks.keys(), gather_results):
                tool_name = tool_call_details[tool_id].function.name
                tool_response: Optional[ToolResponse] = None
                execution_call_id: Optional[str] = None

                if isinstance(gather_result, Exception):
                    self.logger.error(f"Gather caught exception for {tool_name} (ID: {tool_id}): {gather_result}", exc_info=isinstance(gather_result, Exception))
                    tool_response = ToolResponse(
                        name=tool_name, error=str(gather_result), error_type="TOOL_EXECUTION_ERROR",
                        parent_call_id=tool_id, conversation_id=conversation_id
                    )
                elif isinstance(gather_result, tuple) and len(gather_result) >= 2:
                    result_object, execution_call_id, callable_type = gather_result[:3]
                    if isinstance(result_object, ToolResponse):
                        tool_response = result_object
                        tool_response.parent_call_id = tool_id
                        tool_response.call_id = execution_call_id
                    else:
                        self.logger.error(f"Unexpected result type from non-streaming tool call '{tool_name}': {type(result_object)}")
                        tool_response = ToolResponse(
                            name=tool_name, error="Unexpected internal result type from tool call", error_type="INTERNAL_TOOL_RETURN_ERROR",
                            parent_call_id=tool_id, call_id=execution_call_id, conversation_id=conversation_id
                        )
                else:
                    self.logger.error(f"Unexpected type from gather for {tool_name}: {type(gather_result)}")
                    tool_response = ToolResponse(
                        name=tool_name, error="Unexpected internal gather result type", error_type="INTERNAL_GATHER_ERROR",
                        parent_call_id=tool_id, conversation_id=conversation_id
                    )

                if tool_response:
                    results.append(tool_response)
                    if not tool_response.error:
                        any_tool_succeeded = True
                        self.logger.debug(f"Tool {tool_name} (ID: {tool_id}, ExecID: {execution_call_id}) completed successfully.")
                    else:
                        self.logger.warning(f"Tool {tool_name} (ID: {tool_id}, ExecID: {execution_call_id}) failed: {tool_response.error_type} - {tool_response.error}")
                else:
                     self.logger.error(f"Failed to determine ToolResponse for {tool_name} (ID: {tool_id}) after gather.")

        return results, any_tool_succeeded, creation_events


# Optional: Register ConversationManager if needed by a framework registry
# from .registry import manager_registry # Example import
# manager_registry.register(ConversationManager)
