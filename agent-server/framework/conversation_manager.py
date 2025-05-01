# agent-server/framework/conversation_manager.py
import asyncio
import json
import uuid
from asyncio import Queue
from typing import TYPE_CHECKING, Any, AsyncGenerator, Dict, List, Optional, Union

# Framework imports
from .enhanced_logger import get_logger, LogEventType
from .openai_utils import convert_to_openai_messages, create_error_chunk
from .utils.serialization import serialize_tool_result
from .models import AgentResponse, ToolResponse
from .request_tracer import tracer
from prompts import get_system_prompt

# Type checking to avoid circular import for BaseAgent hint
if TYPE_CHECKING:
    from .base_agent import BaseAgent

from collections.abc import AsyncGenerator as AsyncGeneratorABC
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk


logger = get_logger() # Get the shared enhanced logger

# Constants
MAX_DEPTH = 5 # Consider making this configurable via agent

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

    async def run_streaming(self, messages: List[Dict[str, Any]], log_context_ids: Dict[str, str], conversation_id: str) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Run a conversation with streaming responses, handling LLM interaction and tool calls,
        including concurrent processing of regular tools and streaming sub-agents using a queue.
        """
        all_chunks = []
        message_id = log_context_ids.get("message_id", f"msg_{uuid.uuid4().hex[:8]}")
        log_context = {**log_context_ids, "message_id": message_id}
        depth = 0
        active_stream_iterators = {}
        chunk_queue: Queue[Union[Dict, None]] = Queue()
        background_tasks = set()

        stream_start = {"type": "stream_start", "role": "assistant"}
        all_chunks.append(stream_start)
        yield stream_start
        self.logger.debug("Yielded stream_start")

        master_agent_name = self.agent.name
        master_agent_call_id = log_context_ids.get("call_id", "unknown_run")

        try:
            with self.logger.with_context(**log_context):
                self.logger.info(f"Starting agent streaming conversation (depth {depth+1})")

            while depth < MAX_DEPTH:
                depth += 1
                self.logger.debug(f"Entering conversation depth {depth}")
                llm_response_content = ""
                tool_calls_this_turn: Dict[str, Dict] = {}
                pending_tool_calls = {}
                results_for_history = {}
                active_stream_iterators = {}
                background_tasks = set()
                tool_tasks_count = 0

                try: # LLM Call
                    openai_tools = self.agent.tool_manager.get_openai_tools()
                    openai_messages = convert_to_openai_messages(messages)
                    if not any(m.get("role") == "system" for m in openai_messages):
                        openai_messages.insert(0, {"role": "system", "content": self.agent.system_prompt})

                    stream = self.agent.llm_service.create_stream(
                        messages=openai_messages,
                        model=self.agent.llm_config.get("model"),
                        temperature=self.agent.llm_config.get("temperature", 0.7),
                        tools=openai_tools,
                        tool_choice="auto"
                    )
                    index_to_id_map = {}
                    self.logger.debug("Starting LLM stream processing...")
                    async for chunk in stream:
                        if not isinstance(chunk, ChatCompletionChunk) or not chunk.choices: continue
                        delta = chunk.choices[0].delta
                        finish_reason = chunk.choices[0].finish_reason
                        if delta.content:
                            llm_response_content += delta.content
                            content_chunk = {"type": "content", "role": "assistant", "content": delta.content}
                            content_chunk["execution_context"] = {
                                "agent_name": master_agent_name,
                                "agent_call_id": master_agent_call_id
                            }
                            all_chunks.append(content_chunk); await chunk_queue.put(content_chunk)
                        if delta.tool_calls:
                            for tool_call_chunk in delta.tool_calls:
                                chunk_index=getattr(tool_call_chunk, 'index', None); chunk_id=tool_call_chunk.id; chunk_func=tool_call_chunk.function
                                if chunk_index is not None and not chunk_id and chunk_index in index_to_id_map: chunk_id = index_to_id_map[chunk_index]
                                if chunk_id and chunk_index is not None: index_to_id_map[chunk_index] = chunk_id
                                if not chunk_id: continue
                                if chunk_id not in pending_tool_calls: pending_tool_calls[chunk_id] = {"name": None, "args_chunks": [], "is_name_complete": False}
                                tool_call_data = pending_tool_calls[chunk_id]
                                if chunk_func and chunk_func.name and not tool_call_data["is_name_complete"]:
                                    tool_call_data["name"] = chunk_func.name; tool_call_data["is_name_complete"] = True
                                    # Don't send tool_start here yet, wait until execute_and_process confirms type
                                    # start_chunk = {"type": "tool_start", ...}
                                    # start_chunk["execution_context"] = { ... }
                                    # await chunk_queue.put(start_chunk)
                                    tracer.log(LogEventType.TOOL_START, {"tool_name": chunk_func.name, "tool_call_id": chunk_id, "arguments": "(pending)"}, agent=self.agent.name, tool=chunk_func.name)
                                if chunk_func and chunk_func.arguments: tool_call_data["args_chunks"].append(chunk_func.arguments)
                        if finish_reason:
                            with self.logger.with_context(**log_context): self.logger.info(f"LLM stream finished.", data={"finish_reason": finish_reason})
                            if finish_reason == "tool_calls":
                                for tool_id, tool_data in pending_tool_calls.items():
                                    if tool_data.get("name"): tool_calls_this_turn[tool_id] = {"name": tool_data["name"], "args_str": "".join(tool_data.get("args_chunks", []))}
                            break
                    self.logger.debug("Finished LLM stream processing loop.")
                except Exception as e:
                    with self.logger.with_context(**log_context): self.logger.error(f"Error during LLM stream processing: {str(e)}", exc_info=True)
                    error_chunk = create_error_chunk(error_message=f"Error processing LLM stream: {str(e)}")
                    error_chunk["execution_context"] = {"agent_name": master_agent_name, "agent_call_id": master_agent_call_id}
                    # error_chunk["origin"] = self.agent.name # Removed origin, using context
                    all_chunks.append(error_chunk); await chunk_queue.put(error_chunk)
                    raise e

                # --- Post-LLM Processing ---
                assistant_message = {"role": "assistant", "content": llm_response_content or None}
                if tool_calls_this_turn:
                    assistant_message["tool_calls"] = [{"id": t_id, "type": "function", "function": {"name": t_info["name"], "arguments": t_info["args_str"]}} for t_id, t_info in tool_calls_this_turn.items()]
                messages.append(assistant_message)
                self.logger.debug("Appended assistant message to history.")

                # --- Define Helpers ---
                async def iterate_stream(gen: AsyncGeneratorABC, parent_tool_call_id: str, sub_agent_name: str, sub_agent_call_id: str, queue: Queue):
                    aggregated_content = ""
                    sub_agent_stream_started = False
                    internal_error_encountered = False
                    internal_error_details = None

                    try:
                        base_context = {
                            "agent_name": sub_agent_name,
                            "agent_call_id": sub_agent_call_id,
                            "parent_agent_name": master_agent_name,
                            "parent_tool_call_id": parent_tool_call_id,
                            "callable_type": "sub_agent" # Context for the overall sub-agent stream
                        }
                        async for chunk in gen:
                            forward_chunk = None
                            if not isinstance(chunk, dict):
                                self.logger.warning(f"Received non-dict chunk from sub-agent {sub_agent_name}: {chunk}")
                                forward_chunk = {
                                    "type": "sub_agent_raw_chunk",
                                    "chunk": chunk,
                                    "role": "assistant",
                                    "execution_context": base_context # Add base context
                                }
                            else:
                                chunk_type = chunk.get("type")
                                if chunk_type in ["stream_start", "stream_end"]: continue # Ignore these

                                forward_chunk = chunk.copy()
                                # Add specific tool context if available, merge with base context
                                tool_context = {}
                                if chunk_type in ["tool_start", "tool_end", "error"]:
                                    tool_context["tool_name"] = chunk.get("name")
                                    tool_context["tool_call_id"] = chunk.get("tool_call_id")
                                    # Determine type of nested callable
                                    tool_context["callable_type"] = chunk.get("execution_context", {}).get("callable_type", 'tool')
                                else:
                                     # For content chunks from sub-agent
                                     tool_context["callable_type"] = 'sub_agent_content' # Distinguish sub-agent content

                                forward_chunk["execution_context"] = {**base_context, **tool_context}

                                if chunk_type == "content": aggregated_content += chunk.get("content", "")
                                elif chunk_type == "error":
                                    internal_error_encountered = True
                                    if internal_error_details is None:
                                        internal_error_details = chunk.get("error", {"message": "Unknown sub-agent error"})

                            if forward_chunk:
                                self.logger.debug(f"Forwarding chunk from sub-agent {sub_agent_name}: {forward_chunk.get('type', 'N/A')}")
                                all_chunks.append(forward_chunk)
                                await queue.put(forward_chunk)

                    except Exception as stream_e:
                         internal_error_encountered = True
                         self.logger.error(f"Error iterating sub-agent stream for '{sub_agent_name}' (ID: {parent_tool_call_id}, CallID: {sub_agent_call_id}): {stream_e}", exc_info=True)
                         err_msg = f"Sub-agent stream iteration error: {stream_e}"
                         internal_error_details = {"message": err_msg, "type": "SUBAGENT_ITERATION_ERROR"}
                         results_for_history[parent_tool_call_id] = json.dumps({"error": err_msg, "error_type": "SUBAGENT_ITERATION_ERROR"})
                         self.agent.call_tracker.end_call(call_id=sub_agent_call_id, error=str(stream_e))
                         tracer.log(LogEventType.AGENT_ERROR, {"tool_name": sub_agent_name, "error": str(stream_e)}, agent=self.agent.name, tool=sub_agent_name)
                         error_chunk = create_error_chunk(tool_call_id=parent_tool_call_id, error_message=err_msg)
                         error_chunk["execution_context"] = {
                             "agent_name": sub_agent_name, "agent_call_id": sub_agent_call_id,
                             "parent_agent_name": master_agent_name, "parent_tool_call_id": parent_tool_call_id,
                             "callable_type": "sub_agent", # Error occurred for the sub-agent call
                             "error_origin": "iteration"
                         }
                         all_chunks.append(error_chunk); await queue.put(error_chunk)
                    finally:
                        # Create final status chunk for the *parent* sub-agent call
                        final_status_chunk = None
                        final_result_for_history = None # Store the definitive result for history

                        base_final_context = {
                             "agent_name": sub_agent_name, # Correct: Use sub_agent_name
                             "agent_call_id": sub_agent_call_id,
                             "parent_agent_name": master_agent_name,
                             "parent_tool_call_id": parent_tool_call_id,
                             "callable_type": "sub_agent" # Type of the completed call
                        }

                        # --- Determine Final Status ---
                        # Priority 1: Did the sub-agent produce a final aggregated result?
                        if aggregated_content:
                            final_result_for_history = json.dumps({"result": aggregated_content, "status": "completed"})
                            self.agent.call_tracker.end_call(call_id=sub_agent_call_id, result={"summary": aggregated_content[:100] + "..."})
                            final_status_chunk = {
                                "type": "tool_end", "role": "tool",
                                "tool_call_id": parent_tool_call_id,
                                "name": sub_agent_name, # Correct: Use sub_agent_name
                                "content": serialize_tool_result({"result": aggregated_content, "status": "completed"}, sub_agent_name)
                            }
                            self.logger.debug(f"Sub-agent {sub_agent_name} completed successfully with content.")

                        # Priority 2: If no content, did an internal error occur that wasn't handled?
                        elif internal_error_encountered:
                            error_summary = internal_error_details or {"message": "Sub-agent failed internally.", "type": "SUBAGENT_INTERNAL_FAILURE"}
                            final_result_for_history = json.dumps({"error": error_summary["message"], "error_type": error_summary.get("type", "SUBAGENT_INTERNAL_FAILURE")})
                            # Ensure call tracker reflects error only if not already ended successfully
                            if sub_agent_call_id in self.agent.call_tracker.active_calls:
                                self.agent.call_tracker.end_call(call_id=sub_agent_call_id, error=error_summary["message"])
                            final_status_chunk = create_error_chunk(tool_call_id=parent_tool_call_id, error_message=error_summary["message"])
                            final_status_chunk["name"] = sub_agent_name # Correct: Use sub_agent_name
                            final_status_chunk["error"]["type"] = error_summary.get("type", "SUBAGENT_INTERNAL_FAILURE")
                            self.logger.warning(f"Sub-agent {sub_agent_name} finished with error: {error_summary['message']}")

                        # Priority 3: Sub-agent finished without content and without explicit error (maybe just tool calls?)
                        else:
                             # Consider this a success, but with no textual output from the sub-agent itself.
                             # The master agent will just see the tool calls happened.
                             final_result_for_history = json.dumps({"result": None, "status": "completed_no_content"})
                             if sub_agent_call_id in self.agent.call_tracker.active_calls:
                                 self.agent.call_tracker.end_call(call_id=sub_agent_call_id, result={"status": "completed_no_content"})
                             final_status_chunk = {
                                 "type": "tool_end", "role": "tool",
                                 "tool_call_id": parent_tool_call_id,
                                 "name": sub_agent_name, # Correct: Use sub_agent_name
                                 "content": serialize_tool_result({"result": None, "status": "completed_no_content"}, sub_agent_name)
                             }
                             self.logger.debug(f"Sub-agent {sub_agent_name} completed without generating final content.")


                        # --- Update History and Send Final Chunk ---
                        if parent_tool_call_id not in results_for_history and final_result_for_history:
                             results_for_history[parent_tool_call_id] = final_result_for_history

                        if final_status_chunk:
                            final_status_chunk["execution_context"] = base_final_context # Add context
                            self.logger.debug(f"Putting final status chunk for sub-agent {sub_agent_name} (ID: {parent_tool_call_id}): Type: {final_status_chunk.get('type')}, Status in Content: {json.loads(final_status_chunk.get('content', '{}')).get('status', 'N/A') if final_status_chunk.get('type') == 'tool_end' else 'N/A'}")
                            await queue.put(final_status_chunk)
                        else:
                             # This case should ideally not happen with the new logic, but log if it does.
                             self.logger.warning(f"No final status chunk determined for sub-agent {sub_agent_name} (ID: {parent_tool_call_id}). Aggregated Content: {bool(aggregated_content)}, Error Encountered: {internal_error_encountered}")


                        await queue.put(None) # Sentinel

                async def execute_and_process(tool_id: str, tool_name: str, tool_args_str: str, queue: Queue):
                    nonlocal results_for_history, active_stream_iterators
                    execution_call_id: Optional[str] = None
                    callable_type: Optional[str] = None

                    try:
                        args = json.loads(tool_args_str) if tool_args_str else {}
                        tool_call_result, execution_call_id, callable_type = await self.agent.call_tool(
                            tool_name=tool_name, tool_call_id=tool_id,
                            conversation_id=conversation_id, stream=True, **args
                        )

                        # Put the definitive tool_start chunk NOW
                        start_chunk_context = {
                             "agent_name": self.agent.name, "agent_call_id": master_agent_call_id,
                             "tool_name": tool_name, "tool_call_id": tool_id,
                             "callable_type": callable_type
                        }
                        start_chunk = {"type": "tool_start", "role": "tool", "tool_call_id": tool_id, "name": tool_name, "content": "", "execution_context": start_chunk_context}
                        await queue.put(start_chunk)

                        if isinstance(tool_call_result, AsyncGeneratorABC): # Sub-agent
                             iterator_task = asyncio.create_task(iterate_stream(tool_call_result, tool_id, execution_call_id, tool_name, queue))
                             active_stream_iterators[tool_id] = (iterator_task, execution_call_id)
                        elif isinstance(tool_call_result, ToolResponse): # Regular tool
                             serialized_result = serialize_tool_result(tool_call_result, tool_name)
                             results_for_history[tool_id] = serialized_result
                             context = { # Context for tool_end/error
                                 "agent_name": self.agent.name, "agent_call_id": master_agent_call_id,
                                 "tool_name": tool_name, "tool_call_id": tool_id,
                                 "callable_type": callable_type
                             }
                             if tool_call_result.error:
                                 error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=tool_call_result.error)
                                 error_chunk["name"] = tool_name # Ensure name is present
                                 error_chunk["error"]["type"] = tool_call_result.error_type
                                 error_chunk["execution_context"] = context
                                 await queue.put(error_chunk)
                             else:
                                 result_chunk = {"type": "tool_end", "role": "tool", "tool_call_id": tool_id, "name": tool_name, "content": serialized_result, "execution_context": context}
                                 await queue.put(result_chunk)
                             await queue.put(None) # Signal completion
                        else: raise TypeError(f"Unexpected result type from call_tool: {type(tool_call_result)}")

                    except json.JSONDecodeError as e:
                        self.logger.error(f"JSON decode error for tool {tool_name} args (ID: {tool_id}): {e}")
                        err_msg = f"Invalid JSON arguments: {e}"; error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=err_msg)
                        context = {
                             "agent_name": self.agent.name, "agent_call_id": master_agent_call_id,
                             "tool_name": tool_name, "tool_call_id": tool_id, "callable_type": 'unknown'
                        }
                        error_chunk["name"] = tool_name # Add name
                        error_chunk["execution_context"] = context
                        await queue.put(error_chunk)
                        results_for_history[tool_id] = json.dumps({"error": err_msg, "error_type": "JSON_DECODE_ERROR"})
                        await queue.put(None)
                    except Exception as e:
                        self.logger.error(f"Error setting up execution for tool {tool_name} (ID: {tool_id}): {e}", exc_info=True)
                        err_msg = f"Failed setup or execution for {tool_name}: {e}"; error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=err_msg)
                        context = {
                            "agent_name": self.agent.name, "agent_call_id": master_agent_call_id,
                            "tool_name": tool_name, "tool_call_id": tool_id, "callable_type": callable_type or 'unknown'
                        }
                        error_chunk["name"] = tool_name # Add name
                        error_chunk["execution_context"] = context
                        await queue.put(error_chunk)
                        results_for_history[tool_id] = json.dumps({"error": err_msg, "error_type": "EXECUTION_SETUP_ERROR"})
                        if execution_call_id and execution_call_id in self.agent.call_tracker.active_calls:
                             self.agent.call_tracker.end_call(call_id=execution_call_id, error=err_msg)
                        # ... logging warnings ...
                        await queue.put(None)

                # --- Create Tool Tasks ---
                if tool_calls_this_turn:
                    self.logger.debug(f"LLM requested {len(tool_calls_this_turn)} tool call(s): {list(tool_calls_this_turn.keys())}")
                    tool_tasks_count = 0
                    for tool_id, tool_info in tool_calls_this_turn.items():
                        tool_name = tool_info.get("name"); tool_args_str = tool_info.get("args_str", "{}")
                        if not tool_name:
                            self.logger.warning(f"Skipping tool call setup for ID {tool_id} due to missing name.")
                            # Put error chunk for missing name directly onto queue
                            missing_name_err = "Tool name missing in LLM response"
                            error_chunk = create_error_chunk(tool_call_id=tool_id, error_message=missing_name_err)
                            error_chunk["execution_context"] = {"agent_name": self.agent.name, "agent_call_id": master_agent_call_id}
                            error_chunk["origin"] = self.agent.name
                            await chunk_queue.put(error_chunk)
                            results_for_history[tool_id] = json.dumps({"error": missing_name_err, "error_type": "STREAM_ERROR"})
                            await chunk_queue.put(None); continue # Skip task creation, but send sentinel
                        self.logger.debug(f"Creating task for tool: {tool_name} (ID: {tool_id})")
                        task = asyncio.create_task(execute_and_process(tool_id, tool_name, tool_args_str, chunk_queue))
                        background_tasks.add(task); task.add_done_callback(background_tasks.discard)
                        tool_tasks_count += 1
                    self.logger.debug(f"Successfully created {tool_tasks_count} tool execution task(s).")
                else:
                    self.logger.debug("LLM did not request tool calls.")
                    tool_tasks_count = 0

                # --- Process Queue ---
                finished_tools = 0
                self.logger.debug(f"Starting queue processing. Expecting {tool_tasks_count} tool completion sentinel(s).")
                while not (chunk_queue.empty() and finished_tools >= tool_tasks_count):
                    try: chunk = await asyncio.wait_for(chunk_queue.get(), timeout=10.0)
                    except asyncio.TimeoutError:
                        self.logger.warning(f"Queue get timed out after 10s. Processed {finished_tools}/{tool_tasks_count} sentinels. Queue size: {chunk_queue.qsize()}. Breaking loop.")
                        break
                    if chunk is None:
                        finished_tools += 1
                        self.logger.debug(f"Received sentinel, {finished_tools}/{tool_tasks_count} tools finished.")
                    else:
                        self.logger.debug(f"Yielding chunk from queue: {chunk.get('type', 'N/A')}")
                        yield chunk
                    chunk_queue.task_done()
                if finished_tools < tool_tasks_count:
                    self.logger.warning(f"Queue processing finished, but only received {finished_tools}/{tool_tasks_count} sentinels.")
                else:
                    self.logger.debug(f"Finished processing queue. Received all {tool_tasks_count} expected sentinels.")

                # --- Append History ---
                if tool_calls_this_turn:
                    self.logger.debug("Appending tool results to message history for next turn.")
                    for tool_id in tool_calls_this_turn.keys():
                        if tool_id in results_for_history:
                            result_content = results_for_history[tool_id]
                            messages.append({"role": "tool", "tool_call_id": tool_id, "content": result_content})
                            # Log success/failure based on parsing result_content (optional, for clarity)
                            try:
                                result_dict = json.loads(result_content)
                                if "error" in result_dict:
                                     self.logger.warning(f"Tool call {tool_id} ({tool_calls_this_turn[tool_id]['name']}) reported an error: {result_dict.get('error')}")
                                else:
                                     self.logger.debug(f"Tool call {tool_id} ({tool_calls_this_turn[tool_id]['name']}) succeeded.")
                            except Exception as e:
                                self.logger.warning(f"Could not parse result for logging success/error (tool_id: {tool_id}): {e}")
                        else:
                             self.logger.error(f"Result missing for tool_id {tool_id} after queue processing.")
                             messages.append({"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"error": "Result missing after processing", "error_type": "INTERNAL_ERROR"})})

                # --- Loop Continuation/Break ---
                if not tool_calls_this_turn: break # Break if LLM stopped
                # Always continue if tools were called, regardless of success
                self.logger.info(f"Completed depth {depth}, continuing conversation.")

            # End of while loop
            self.logger.debug("Exited main conversation loop.")

        except Exception as outer_e:
            self.logger.error(f"Error in streaming conversation loop: {outer_e}", exc_info=True)
            try:
                error_chunk = create_error_chunk(error_message=f"Conversation loop error: {outer_e}")
                error_chunk["execution_context"] = {"agent_name": master_agent_name, "agent_call_id": master_agent_call_id}
                error_chunk["origin"] = self.agent.name
                yield error_chunk # Yield directly
            except Exception as yield_e:
                self.logger.error(f"Failed to yield final error chunk: {yield_e}")
            return # Stop the generator

        finally:
            self.logger.debug("Entering finally block of _run_conversation_streaming.")
            if depth >= MAX_DEPTH:
                 self.logger.warning(f"Maximum conversation depth ({MAX_DEPTH}) reached.")
                 error_chunk = create_error_chunk("Maximum conversation depth exceeded.")
                 error_chunk["execution_context"] = {"agent_name": master_agent_name, "agent_call_id": master_agent_call_id}
                 error_chunk["origin"] = self.agent.name
                 try: yield error_chunk
                 except Exception: self.logger.warning("Failed to yield max depth error chunk.")

            tasks_to_cancel = list(background_tasks)
            for iterator_task, _ in active_stream_iterators.values():
                if iterator_task and not iterator_task.done():
                    if iterator_task not in tasks_to_cancel: tasks_to_cancel.append(iterator_task)
            if tasks_to_cancel:
                 self.logger.info(f"Attempting to cancel {len(tasks_to_cancel)} lingering task(s)...")
                 for task in tasks_to_cancel:
                     try:
                         if not task.done(): task.cancel()
                     except Exception as cancel_exc: self.logger.warning(f"Exception during task cancellation request: {cancel_exc}")
                 results = await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
                 self.logger.info(f"Lingering task cancellation gather complete. Results: {results}")

            with self.logger.with_context(**log_context):
                 self.logger.info("Agent streaming response completed", event=LogEventType.AGENT_END, data={"final_depth": depth})
            stream_end = {"type": "stream_end", "role": "assistant"}
            try: self.logger.debug("Yielding final stream_end chunk."); yield stream_end
            except Exception as final_yield_e: self.logger.warning(f"Could not yield stream_end chunk: {final_yield_e}")
            self.logger.debug("Exiting finally block.")


    async def run_non_streaming(self, messages: List[Dict], log_context_ids: Dict[str, Any], conversation_id: str) -> AgentResponse:
        """
        Handles the conversation loop for non-streaming responses.
        (Moved from BaseAgent._run_conversation_non_streaming)
        """
        tool_results_history: List[ToolResponse] = []
        all_events = []
        depth = 0
        log_context = log_context_ids
        final_content = "No response generated."

        with self.logger.with_context(**log_context):
            self.logger.info("Starting agent non-streaming conversation")

        try:
            while depth < MAX_DEPTH:
                depth += 1
                all_events.append({"type": "depth", "depth": depth})

                openai_tools = self.agent.tool_manager.get_openai_tools()
                openai_messages = convert_to_openai_messages(messages)

                if not any(m.get("role") == "system" for m in openai_messages):
                    current_system_prompt = get_system_prompt(
                        agent_type=self.agent.name,
                        enabled_tools=[tool.name for tool in self.agent.tool_manager.tools.values()],
                    )
                    openai_messages.insert(0, {"role": "system", "content": current_system_prompt})

                try:
                    if depth == 1: self.logger.info("LLM request with tools (non-streaming)", ...)
                    completion = await self.agent.llm_service.create_completion(
                        messages=openai_messages,
                        model=self.agent.llm_config.get("model"),
                        temperature=self.agent.llm_config.get("temperature", 0.2),
                        tools=openai_tools,
                        tool_choice="auto" if openai_tools else None
                    )
                    llm_message = completion.choices[0].message
                except Exception as e:
                    all_events.append({"type": "error", "error_type": "LLM_ERROR", "error": str(e)})
                    return AgentResponse(
                        content=f"LLM communication error: {e}", message_id=log_context["message_id"], conversation_id=conversation_id,
                        error=str(e), error_type=type(e).__name__, tool_results=tool_results_history
                    )

                messages.append(llm_message.model_dump(exclude_unset=True))

                if not llm_message.tool_calls:
                    final_content = llm_message.content or ""; break

                tool_tasks = {}
                tool_call_details: Dict[str, Any] = {tc.id: tc for tc in llm_message.tool_calls}
                tasks_creation_failed = False

                for tool_call in llm_message.tool_calls:
                    tool_name = tool_call.function.name; tool_id = tool_call.id
                    all_events.append({"type": "tool_start", "tool_name": tool_name, "tool_id": tool_id})
                    try:
                        args = json.loads(tool_call.function.arguments)
                        task = asyncio.create_task(self.agent.call_tool(
                            tool_name, tool_call_id=tool_id, conversation_id=conversation_id, stream=False, **args
                        ))
                        tool_tasks[tool_id] = task
                    except Exception as e:
                        tasks_creation_failed = True
                        err_type = "JSON_DECODE_ERROR" if isinstance(e, json.JSONDecodeError) else "TASK_CREATION_ERROR"
                        err_msg = f"Failed to create/parse task for {tool_name}: {e}"
                        all_events.append({"type": "error", "error_type": err_type, "tool_name": tool_name, "tool_id": tool_id, "error": str(e)})
                        error_resp = ToolResponse(name=tool_name, result=None, call_id=None, parent_call_id=tool_id, error=err_msg, error_type=err_type, conversation_id=conversation_id)
                        tool_results_history.append(error_resp)
                        messages.append({"role": "tool", "tool_call_id": tool_id, "content": serialize_tool_result(error_resp)})

                if not tool_tasks and tasks_creation_failed:
                     all_events.append({"type": "warning", "message": "No valid tool tasks created due to errors"})
                     final_content = llm_message.content or ""; break

                if tool_tasks:
                    # results_or_exceptions will contain tuples (result, call_id) or Exceptions
                    results_or_exceptions = await asyncio.gather(*tool_tasks.values(), return_exceptions=True)

                    any_tool_succeeded = False
                    current_turn_results: List[ToolResponse] = []

                    # Modify this loop to handle the tuple
                    for tool_id, gather_result in zip(tool_tasks.keys(), results_or_exceptions):
                        tool_name = tool_call_details[tool_id].function.name
                        tool_response: Optional[ToolResponse] = None
                        execution_call_id: Optional[str] = None # Keep track of call_id if available

                        if isinstance(gather_result, Exception):
                             # Handle exceptions raised by the task/gather itself
                            self.logger.error(f"Gather caught exception for {tool_name} (ID: {tool_id}): {gather_result}")
                            tool_response = ToolResponse(name=tool_name, error=str(gather_result), error_type="GATHER_EXCEPTION", parent_call_id=tool_id, conversation_id=conversation_id)
                            # We likely don't have an execution_call_id here
                        elif isinstance(gather_result, tuple) and len(gather_result) == 2:
                            # Unpack the tuple (result_object, call_id)
                            result_object, execution_call_id = gather_result
                            if isinstance(result_object, ToolResponse):
                                tool_response = result_object
                                # Ensure the correct execution_call_id is associated if needed later
                                if tool_response.call_id != execution_call_id:
                                     self.logger.warning(f"Mismatch between ToolResponse call_id ({tool_response.call_id}) and execution call_id ({execution_call_id}) for {tool_name}")
                                     # Prefer the one from ToolResponse if it exists, otherwise use execution_call_id
                                     tool_response.call_id = tool_response.call_id or execution_call_id
                            else:
                                # Unexpected type within the tuple
                                self.logger.error(f"Unexpected type in gather result tuple for {tool_name}: {type(result_object)}")
                                tool_response = ToolResponse(name=tool_name, error="Unexpected result type from tool call tuple", error_type="INTERNAL_TUPLE_ERROR", parent_call_id=tool_id, call_id=execution_call_id, conversation_id=conversation_id)
                        else:
                            # Unexpected result type directly from gather (not Exception or Tuple)
                            self.logger.error(f"Unexpected type from gather for {tool_name}: {type(gather_result)}")
                            tool_response = ToolResponse(name=tool_name, error="Unexpected gather result type", error_type="INTERNAL_GATHER_ERROR", parent_call_id=tool_id, conversation_id=conversation_id)

                        # Process the final tool_response
                        if tool_response:
                            current_turn_results.append(tool_response)
                            messages.append({"role": "tool", "tool_call_id": tool_id, "content": serialize_tool_result(tool_response)})
                            if not tool_response.error:
                                any_tool_succeeded = True

                    tool_results_history.extend(current_turn_results)

                    if not any_tool_succeeded:
                        self.logger.warning(f"No tools succeeded in non-streaming depth {depth}.")
                        if depth >= MAX_DEPTH: all_events.append(...); break
                        else: all_events.append(...); continue

            # --- Loop End ---
            agent_response = AgentResponse(
                 content=final_content, message_id=log_context["message_id"],
                 tool_results=tool_results_history, conversation_id=conversation_id,
                 error=None, error_type=None
            )
            self.logger.info("Agent non-streaming response completed successfully.")
            return agent_response

        except Exception as e:
            self.logger.error(f"Error in non-streaming conversation loop: {e}", exc_info=True)
            return AgentResponse(
                content=final_content, message_id=log_context["message_id"],
                tool_results=tool_results_history, conversation_id=conversation_id,
                error=f"Conversation loop error: {e}", error_type=type(e).__name__
            )
