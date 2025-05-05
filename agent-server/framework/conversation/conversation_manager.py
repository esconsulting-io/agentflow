# agent-server/framework/conversation/conversation_manager.py
import asyncio
import json
import uuid
from asyncio import Queue
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import (
    TYPE_CHECKING,
    Any,
)

# Framework imports
from ..enhanced_logger import (
    LogEventType,
    call_id_var,
    conversation_id_var,
    get_logger,
    message_id_var,
)
from ..llm_service import LLMService
from ..models import (
    AgentResponse,
    CallableType,
    ChunkType,
    ErrorOrigin,
    ToolResponse,
)
from ..openai_utils import convert_to_openai_messages, create_error_chunk
from ..utils.serialization import serialize_tool_result
from .history_manager import HistoryManager, InvalidMessageError
from .llm_processor import LLMProcessor, StreamingTurnResult

# Import the new processor class
from .tool_executor import ToolExecutor

# Import the error class
from error_handling import FrameworkError

# Type checking to avoid circular import for BaseAgent hint
if TYPE_CHECKING:

    from ..base_agent import BaseAgent


logger = get_logger()  # Get the shared enhanced logger

# Constants
MAX_DEPTH = 5


class StreamingResultCollector:
    """
    Consumes the execution chunk queue, yields chunks for forwarding,
    and collects final tool results/errors required for history.
    """

    # Consider making timeouts configurable if needed later
    DEFAULT_ITEM_TIMEOUT = 60.0
    DEFAULT_TOTAL_TIMEOUT = 120.0

    def __init__(
        self,
        chunk_queue: Queue[dict | None],
        expected_sentinels: int,
        ids_requiring_history: set[str],
    ):
        """
        Initializes the StreamingResultCollector.

        Args:
            chunk_queue: The queue to consume chunks from.
            expected_sentinels: The number of None sentinels expected.
            ids_requiring_history: Set of tool_call_ids whose results are needed.
        """
        if not isinstance(chunk_queue, Queue):
            raise TypeError("chunk_queue must be an asyncio.Queue")
        if not isinstance(expected_sentinels, int) or expected_sentinels < 0:
            raise ValueError("expected_sentinels must be a non-negative integer")
        if not isinstance(ids_requiring_history, set):
            raise TypeError("ids_requiring_history must be a set")

        self._chunk_queue = chunk_queue
        self._expected_sentinels = expected_sentinels
        self._ids_requiring_history = ids_requiring_history
        self._results_for_history: dict[str, str] = {}
        self._processed_sentinels = 0
        self._was_successful = False  # Track if processing completed normally
        self.logger = logger
        self.logger.debug("StreamingResultCollector initialized.")

    @property
    def results(self) -> dict[str, str]:
        """Returns the collected results suitable for history appending."""
        if not self._was_successful:
            self.logger.warning(
                "Accessing results, but collector did not complete successfully."
            )
        return self._results_for_history

    @property
    def successful(self) -> bool:
        """Indicates if the processing completed without timeouts or major errors."""
        return self._was_successful

    async def run(self) -> AsyncGenerator[dict[str, Any], None]:
        """
        Runs the consumption loop.

        Yields:
            Individual chunk dictionaries received from the queue (excluding sentinels).

        Raises:
            Exception: Propagates critical errors during queue processing.
        """
        self._results_for_history = {}  # Reset results for this run
        self._processed_sentinels = 0
        self._was_successful = False  # Reset success flag

        self.logger.debug(
            f"Collector: Starting run. Expecting {self._expected_sentinels} sentinel(s). Target IDs: {self._ids_requiring_history}"
        )
        loop = asyncio.get_running_loop()
        start_time = loop.time()

        try:
            while True:
                # --- Termination Condition Check ---
                if self._processed_sentinels >= self._expected_sentinels:
                    if self._chunk_queue.empty():
                        self.logger.debug("Collector loop exiting: Conditions met.")
                        self._was_successful = True  # Mark successful completion
                        break
                    else:
                        self.logger.debug(
                            "All sentinels received, but queue not empty. Continuing."
                        )

                # --- Timeout Calculation ---
                elapsed_time = loop.time() - start_time
                if elapsed_time > self.DEFAULT_TOTAL_TIMEOUT:
                    self.logger.warning(
                        f"Collector: Total processing time exceeded {self.DEFAULT_TOTAL_TIMEOUT:.1f}s. Breaking loop."
                    )
                    break  # Mark as unsuccessful

                remaining_item_timeout = max(0.1, self.DEFAULT_ITEM_TIMEOUT)
                remaining_total_timeout = max(
                    0.1, self.DEFAULT_TOTAL_TIMEOUT - elapsed_time
                )
                current_timeout = min(remaining_item_timeout, remaining_total_timeout)

                # --- Get Item from Queue ---
                try:
                    item = await asyncio.wait_for(
                        self._chunk_queue.get(), timeout=current_timeout
                    )

                    if item is None:
                        # --- Process Sentinel ---
                        self._processed_sentinels += 1
                        self.logger.debug(
                            f"Collector: Received sentinel ({self._processed_sentinels}/{self._expected_sentinels})."
                        )
                    elif isinstance(item, dict):
                        # --- Process Chunk ---
                        self._collect_result_if_needed(item)
                        # Yield the chunk to the ConversationManager
                        yield item
                    else:
                        self.logger.warning(
                            f"Collector: Received unexpected item type from queue: {type(item)}. Skipping."
                        )

                    # Mark item as processed regardless of type
                    self._chunk_queue.task_done()

                except asyncio.TimeoutError:
                    self.logger.warning(
                        f"Collector: Timed out after {current_timeout:.1f}s waiting for next item. Received {self._processed_sentinels}/{self._expected_sentinels} sentinels."
                    )
                    break  # Mark as unsuccessful

                except Exception as inner_e:
                    # Catch error during queue.get or _collect_result_if_needed
                    self.logger.error(
                        f"Collector: Exception during item processing: {inner_e}",
                        exc_info=True,
                    )
                    # Yield an error chunk to notify the caller
                    yield create_error_chunk(
                        error_message=f"Collector error: {inner_e}"
                    )
                    # Depending on policy, might break or continue
                    break  # Break on internal processing error

        except Exception as outer_e:
            # Catch unexpected errors in the loop logic itself
            self.logger.error(
                f"Collector: Unhandled exception in run loop: {outer_e}", exc_info=True
            )
            raise  # Propagate critical errors

        finally:
            # --- Loop Finished ---
            if not self._was_successful:
                self.logger.warning(
                    "Collector run finished unsuccessfully (timeout or error)."
                )
            elif self._processed_sentinels < self._expected_sentinels:
                self.logger.warning(
                    f"Collector run finished, but received only {self._processed_sentinels}/{self._expected_sentinels} expected sentinels."
                )
            else:
                self.logger.debug(
                    f"Collector run finished successfully. Received all {self._expected_sentinels} expected sentinels."
                )

    def _collect_result_if_needed(self, chunk: dict[str, Any]):
        """Checks a chunk and stores its content if it's a final result/error needed for history."""
        chunk_type = chunk.get("type")
        tool_call_id = chunk.get("tool_call_id")

        if tool_call_id and tool_call_id in self._ids_requiring_history:
            if chunk_type == "tool_end":
                self.logger.debug(
                    f"Collector: Capturing tool_end content for history (ID: {tool_call_id})."
                )
                content = chunk.get(
                    "content",
                    json.dumps(
                        {
                            "error": "Missing content in tool_end chunk",
                            "error_type": "INTERNAL_CHUNK_ERROR",
                        }
                    ),
                )
                if not isinstance(content, str):  # Ensure content is stringified
                    content = json.dumps(content)
                self._results_for_history[tool_call_id] = content
            elif chunk_type == "error":
                self.logger.debug(
                    f"Collector: Capturing error chunk content for history (ID: {tool_call_id})."
                )
                error_payload = chunk.get(
                    "error", {"message": "Unknown error occurred in chunk"}
                )
                if not isinstance(error_payload, dict):
                    error_payload = {"message": str(error_payload)}
                # Store the JSON string representation of the error details
                self._results_for_history[tool_call_id] = json.dumps(
                    {
                        "error": error_payload.get("message", "Unknown error"),
                        "error_type": error_payload.get("type", "PROCESSING_ERROR"),
                    }
                )


# --- ConversationManager Class ---
class ConversationManager:
    """Manages the execution flow of an agent's conversation."""

    def __init__(self, agent: "BaseAgent"):
        """
        Initializes the ConversationManager.

        Args:
            agent: The BaseAgent instance this manager is serving.
        """
        self.agent = agent
        self.logger = logger

        # Validate agent components needed for helpers
        if not hasattr(agent, "llm_service") or not isinstance(
            agent.llm_service, LLMService
        ):
            raise ValueError("Agent must have a valid LLMService instance.")
        if not hasattr(agent, "llm_config") or not isinstance(agent.llm_config, dict):
            raise ValueError("Agent must have an llm_config dictionary.")
        if not hasattr(agent, "tool_manager") or not hasattr(
            agent.tool_manager, "get_openai_tools"
        ):
            raise ValueError(
                "Agent must have a ToolManager with get_openai_tools method."
            )

        # Instantiate LLMProcessor (can be shared across runs for this manager instance)
        try:
            self.llm_processor = LLMProcessor(
                llm_service=agent.llm_service,
                llm_config=agent.llm_config,
                agent_tool_getter=agent.tool_manager.get_openai_tools,  # Pass the method itself
                context_creator=self._create_execution_context,  # Pass instance method
            )
        except (TypeError, ValueError) as e:
            self.logger.error(f"Failed to initialize LLMProcessor: {e}", exc_info=True)
            # Propagate initialization error
            raise ValueError(
                f"Failed to initialize LLMProcessor for agent '{agent.name}': {e}"
            ) from e

        self.logger.debug(f"ConversationManager initialized for agent '{agent.name}'.")

    # --- Phase 3: General Improvements Helpers ---

    def _create_execution_context(
        self,
        parent_execution_id: str | None = None,
        chunk_type: str | None = None,
        callable_type: str | CallableType | None = None,
        tool_name: str | None = None,
        llm_tool_call_id: str | None = None,
        execution_id: str | None = None,
        error_origin: ErrorOrigin | None = None,
        sub_agent_name: str | None = None,
        sub_agent_execution_id: str | None = None,
    ) -> dict[str, Any]:
        """Creates a standardized execution_context dictionary for chunks."""

        # Start with base context (master agent, timestamp)
        context = {
            "master_agent_name": self.agent.name,
            "timestamp": datetime.utcnow().isoformat(),
        }

        # Determine the agent_name for this chunk
        context["agent_name"] = sub_agent_name if sub_agent_name else self.agent.name

        # Set the execution_id for this specific chunk/event
        # Use sub_agent_execution_id if provided (from processor), otherwise use execution_id arg, fallback to None
        context["execution_id"] = sub_agent_execution_id if sub_agent_execution_id else execution_id

        # Set the PARENT execution ID (which should now be correctly passed)
        if parent_execution_id:
            context["parent_execution_id"] = parent_execution_id

        # Add other standard context fields
        if callable_type:
            context["callable_type"] = callable_type.value if isinstance(callable_type, CallableType) else callable_type
        if tool_name:
            context["tool_name"] = tool_name
        if llm_tool_call_id:
            context["llm_tool_call_id"] = llm_tool_call_id
        if error_origin:
            context["error_origin"] = error_origin.value

        # Clean up None values
        return {k: v for k, v in context.items() if v is not None}

    # --- Phase 1 & 2 Helpers ---

    # --- UPDATED Run Methods ---

    async def run_streaming(
        self,
        messages: list[dict[str, Any]],
        log_context_ids: dict[str, str],
        conversation_id: str,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """
        Run a conversation with streaming responses using helper methods for each stage.
        """
        message_id = log_context_ids.get("message_id", f"msg_{uuid.uuid4().hex[:8]}")
        # 'call_id' from log_context_ids IS the master agent's execution ID for this run
        master_agent_execution_id = log_context_ids.get(
            "call_id", f"run_{uuid.uuid4().hex[:8]}"
        )

        cv_token_conv = conversation_id_var.set(conversation_id)
        cv_token_msg = message_id_var.set(message_id)
        # Ensure the contextvar for call_id uses the correct master execution ID
        cv_token_call = call_id_var.set(master_agent_execution_id)

        log_context = {
            "conversation_id": conversation_id,
            "message_id": message_id,
            "call_id": master_agent_execution_id,  # Use the correct ID here for logging context
            "agent": self.agent.name,
        }
        depth = 0
        chunk_queue: Queue[dict | None] = Queue()
        ids_requiring_history = set()

        yield {"type": "stream_start", "role": "assistant"}
        self.logger.info("Stream started.")

        master_agent_name = self.agent.name

        try:
            with self.logger.with_context(**log_context):
                self.logger.info(
                    f"Starting agent streaming run (max_depth={MAX_DEPTH})"
                )

            # Ensure system prompt is present initially
            if not any(m.get("role") == "system" for m in messages):
                messages.insert(
                    0, {"role": "system", "content": self.agent.system_prompt}
                )

            # *** Initialize HistoryManager ***
            history_manager = HistoryManager(messages, self.agent.system_prompt)

            # Instantiate ToolExecutor per run (needs conversation_id)
            tool_executor = ToolExecutor(
                self.agent, conversation_id, self._create_execution_context
            )

            # *** Instantiate StreamingResultCollector ***
            collector = StreamingResultCollector(
                chunk_queue, 0, set()
            )  # Initial values, updated later

            tasks_requiring_final_await: list[asyncio.Task] = []

            while depth < MAX_DEPTH:
                depth += 1
                self.logger.info(f"--- Starting conversation depth {depth} ---")
                current_messages = history_manager.get_openai_messages()

                # --- Stage 1: Process LLM Turn using LLMProcessor ---
                llm_turn_result: StreamingTurnResult | None = None
                llm_stream_failed = False
                self.logger.debug("Processing LLM turn...")
                try:
                    llm_stream_gen = self.llm_processor.process_turn_streaming(
                        current_messages,
                        log_context=log_context_ids,
                        master_agent_name=master_agent_name,
                        master_agent_execution_id=master_agent_execution_id,
                    )
                    async for item in llm_stream_gen:
                        if isinstance(item, StreamingTurnResult):
                            llm_turn_result = item
                        elif isinstance(item, dict):
                            yield item
                        else:
                            self.logger.error(
                                f"Unexpected result type from LLM stream: {type(item)}"
                            )

                    if llm_turn_result is None:
                        self.logger.error(
                            "LLM stream finished unexpectedly without final result."
                        )
                        llm_stream_failed = True
                        yield create_error_chunk(
                            error_message="LLM stream processing failed internally.",
                            execution_context=self._create_execution_context(
                                parent_execution_id=master_agent_execution_id,
                                chunk_type=ChunkType.ERROR,
                                error_origin=ErrorOrigin.LLM_STREAM,
                            ),
                        )

                except Exception as llm_e:
                    self.logger.error(
                        f"Aborting depth {depth} due to LLM processing error: {llm_e}",
                        exc_info=False,
                    )
                    yield create_error_chunk(
                        error_message=f"LLM processing failed: {llm_e}",
                        execution_context=self._create_execution_context(
                            parent_execution_id=master_agent_execution_id,
                            chunk_type=ChunkType.ERROR,
                            error_origin=ErrorOrigin.LLM_STREAM,
                        ),
                    )
                    llm_stream_failed = True

                if llm_stream_failed or llm_turn_result is None:
                    break

                self.logger.debug("LLM turn processing completed.")

                # --- Extract results ---
                aggregated_content = llm_turn_result.aggregated_content
                parsed_tool_calls = llm_turn_result.tool_calls
                final_finish_reason = llm_turn_result.finish_reason
                parsing_errors = llm_turn_result.parsing_errors

                # --- Stage 2: Append Assistant Message ---
                self.logger.debug("Appending assistant message to history...")
                try:
                    assistant_tool_calls = None
                    if parsed_tool_calls:
                        assistant_tool_calls = [
                            {
                                "id": t_id,
                                "type": "function",
                                "function": {
                                    "name": t_info["name"],
                                    "arguments": t_info["args_str"],
                                },
                            }
                            for t_id, t_info in parsed_tool_calls.items()
                        ]
                    history_manager.append_assistant_message(
                        content=aggregated_content, tool_calls=assistant_tool_calls
                    )
                except InvalidMessageError as e:
                    self.logger.error(
                        f"Failed to append assistant message: {e}", exc_info=True
                    )
                    # Add context to the error chunk
                    error_context = self._create_execution_context(
                        parent_execution_id=master_agent_execution_id,
                        chunk_type=ChunkType.ERROR,
                        error_origin=ErrorOrigin.HISTORY_APPEND,  # Specific origin
                    )
                    yield create_error_chunk(
                        error_message=f"Internal error appending assistant message: {e}",
                        execution_context=error_context,  # Pass the context
                    )
                    break

                # --- Stage 3: Launch Tool Tasks ---
                launched_tasks: list[asyncio.Task] = []
                if parsed_tool_calls:
                    try:
                        # Launch tasks, returns immediately
                        launched_tasks = await tool_executor.execute_tools_streaming(
                            tool_calls=parsed_tool_calls,
                            chunk_queue=chunk_queue,
                            parent_run_execution_id=master_agent_execution_id,
                        )
                        # Keep track of tasks that need awaiting later
                        tasks_requiring_final_await.extend(launched_tasks)

                    except Exception as tool_launch_err:
                         # Handle errors during the *launching* phase (less likely now)
                         self.logger.error(f"Error launching tool tasks: {tool_launch_err}", exc_info=True)
                         yield create_error_chunk(
                             error_message=f"Error launching tool tasks: {tool_launch_err}",
                             execution_context=self._create_execution_context(
                                 parent_execution_id=master_agent_execution_id,
                                 chunk_type=ChunkType.ERROR,
                                 error_origin=ErrorOrigin.TOOL_EXECUTOR_STREAMING_UNEXPECTED
                             )
                         )
                         break

                else:
                    self.logger.debug("No valid tool calls to launch.")
                    num_tasks = 0 # Ensure num_tasks is 0 if no tool calls

                # --- Stage 4: Process Execution Queue ---
                self.logger.debug("Processing execution queue via StreamingResultCollector...")
                ids_requiring_history = set(parsed_tool_calls.keys()) if parsed_tool_calls else set()
                # Calculate expected sentinels based on *launched* tasks + validation/creation failures
                # (Need a way for executor to signal expected sentinel count if tasks fail creation)
                # Simplification: Assume sentinel count matches launched tasks for now.
                # A more robust solution might involve the executor returning expected count.
                expected_sentinels = len(launched_tasks)

                processed_results_for_history: dict[str, str] = {}
                collector_failed = False
                if expected_sentinels > 0: # Only run collector if tasks were launched
                    collector = StreamingResultCollector(
                        chunk_queue=chunk_queue,
                        expected_sentinels=expected_sentinels,
                        ids_requiring_history=ids_requiring_history,
                    )
                    try:
                        async for chunk in collector.run(): # Consume queue immediately
                            yield chunk # Yield tool/sub-agent chunks

                        if not collector.successful:
                            self.logger.warning("StreamingResultCollector did not complete successfully.")
                            collector_failed = True # Mark failure but potentially continue

                        processed_results_for_history = collector.results

                    except Exception as queue_e:
                        self.logger.error(f"Error running StreamingResultCollector: {queue_e}", exc_info=True)
                        yield create_error_chunk(
                            error_message=f"Error running StreamingResultCollector: {queue_e}",
                            execution_context=self._create_execution_context(
                                parent_execution_id=master_agent_execution_id,
                                chunk_type=ChunkType.ERROR,
                                error_origin=ErrorOrigin.STREAMING_RESULT_COLLECTOR_ERROR
                            )
                        )
                        break # Critical error processing queue

                self.logger.debug("Finished processing execution queue for this depth.")

                # --- Await Background Tasks *AFTER* Processing Queue ---
                if launched_tasks: # Only await if tasks were launched
                    self.logger.debug(f"Awaiting completion of {len(launched_tasks)} background tool tasks...")
                    gather_results = await asyncio.gather(*launched_tasks, return_exceptions=True)
                    self.logger.debug("Background tool tasks completed.")
                    # Process gather_results for any exceptions *not* already handled via queue
                    for i, gather_result in enumerate(gather_results):
                        if isinstance(gather_result, Exception):
                            # TODO: Correlate this error back to a specific tool_call_id
                            # This is complex as gather preserves order but we need the ID.
                            # Maybe store task-to-id mapping when launching?
                            # For now, just log the unhandled background error.
                             self.logger.error(f"Unhandled exception from background tool task {i}: {gather_result}", exc_info=gather_result)
                             # Avoid yielding duplicate errors if possible.

                # Combine results (parsing errors from LLM + collected tool results)
                combined_results_for_history = {
                    **parsing_errors,
                    **processed_results_for_history,
                }

                # --- Stage 5: Append Tool Results ---
                if combined_results_for_history: # Check if there's anything to append
                    self.logger.debug("Appending tool responses to history...")
                    try:
                        history_manager.append_tool_responses(
                            results_for_history=combined_results_for_history
                        )
                    except InvalidMessageError as e:
                        self.logger.error(
                            f"Failed to append tool responses: {e}", exc_info=True
                        )
                        # Add context to the error chunk
                        error_context = self._create_execution_context(
                            parent_execution_id=master_agent_execution_id,
                            chunk_type=ChunkType.ERROR,
                            error_origin=ErrorOrigin.HISTORY_APPEND,  # Specific origin
                        )
                        yield create_error_chunk(
                            error_message=f"Internal error appending tool results: {e}",
                            execution_context=error_context,  # Pass the context
                        )
                        break

                # --- Stage 6: Loop Continuation/Break Logic ---
                if final_finish_reason != "tool_calls" and not parsing_errors:
                    self.logger.info(
                        f"LLM finish reason was '{final_finish_reason}' and no parsing errors. Ending loop at depth {depth}."
                    )
                    break
                if (
                    final_finish_reason == "tool_calls"
                    and not parsed_tool_calls
                    and not parsing_errors
                ):
                    self.logger.info(
                        "LLM indicated tool calls, but none were successfully parsed. Ending loop."
                    )
                    break

                self.logger.info(
                    f"--- Completed depth {depth}, continuing conversation ---"
                )

            # --- End of while loop ---
            if depth >= MAX_DEPTH:
                self.logger.warning(
                    f"Maximum conversation depth ({MAX_DEPTH}) reached."
                )
                yield create_error_chunk(
                    error_message=f"Maximum conversation depth ({MAX_DEPTH}) reached.",
                    # Add context
                    execution_context=self._create_execution_context(
                        parent_execution_id=master_agent_execution_id,
                        chunk_type=ChunkType.ERROR,
                        error_origin=ErrorOrigin.MAX_DEPTH,
                    ),
                )
            self.logger.info("Exited main conversation loop.")

        except Exception as outer_e:
            self.logger.error(
                f"Unhandled error in streaming conversation loop: {outer_e}",
                exc_info=True,
            )
            try:
                error_chunk = create_error_chunk(
                    error_message=f"Conversation loop error: {outer_e}"
                )
                # Use the execution context creator for consistency
                error_chunk["execution_context"] = self._create_execution_context(
                    parent_execution_id=master_agent_execution_id,  # Pass correct ID
                    chunk_type=ChunkType.ERROR,
                    error_origin=ErrorOrigin.UNKNOWN,
                )
                yield error_chunk
            except Exception as yield_e:
                self.logger.error(
                    f"Failed to yield final error chunk after loop error: {yield_e}"
                )
            return

        finally:
            self.logger.debug("Entering finally block of run_streaming.")
            # Check if loop exited due to MAX_DEPTH
            final_ids_requiring_history = (
                ids_requiring_history  # Capture state from last iteration
            )
            if depth >= MAX_DEPTH:
                self.logger.warning(
                    f"Maximum conversation depth ({MAX_DEPTH}) reached."
                )
                # Check if tools were attempted in the final turn
                if final_ids_requiring_history:
                    try:
                        error_chunk = create_error_chunk(
                            error_message=f"Maximum conversation depth ({MAX_DEPTH}) exceeded."
                        )
                        error_chunk["execution_context"] = (
                            self._create_execution_context(
                                parent_execution_id=master_agent_execution_id,
                                chunk_type=ChunkType.ERROR,
                                error_origin=ErrorOrigin.MAX_DEPTH,
                            )
                        )
                        yield error_chunk
                    except Exception:
                        self.logger.warning("Failed to yield max depth error chunk.")

            # --- Final Cleanup ---
            with self.logger.with_context(**log_context):
                self.logger.info(
                    "Agent streaming run completed.",
                    event=LogEventType.AGENT_END,
                    data={"final_depth": depth},
                )
            stream_end = {"type": "stream_end", "role": "assistant"}
            try:
                self.logger.debug("Yielding final stream_end chunk.")
                yield stream_end
            except Exception as final_yield_e:
                self.logger.warning(
                    f"Could not yield stream_end chunk: {final_yield_e}"
                )

            # Reset context vars
            for var, token in zip(
                [conversation_id_var, message_id_var, call_id_var],
                [cv_token_conv, cv_token_msg, cv_token_call],
                strict=False,
            ):
                var.reset(token)
            self.logger.debug("Exiting finally block of run_streaming.")

            # Ensure any remaining tasks in tasks_requiring_final_await are cancelled or awaited?
            # This might be complex if the loop breaks early.
            # Simplest is to rely on gather after the collector loop.
            if tasks_requiring_final_await:
                self.logger.debug(f"Awaiting completion of {len(tasks_requiring_final_await)} background tool tasks...")
                gather_results = await asyncio.gather(*tasks_requiring_final_await, return_exceptions=True)
                self.logger.debug("Background tool tasks completed.")
                # Process gather_results for any exceptions *not* already handled via queue
                for i, gather_result in enumerate(gather_results):
                    if isinstance(gather_result, Exception):
                        # TODO: Correlate this error back to a specific tool_call_id
                        # This is complex as gather preserves order but we need the ID.
                        # Maybe store task-to-id mapping when launching?
                        # For now, just log the unhandled background error.
                         self.logger.error(f"Unhandled exception from background tool task {i}: {gather_result}", exc_info=gather_result)
                         # Avoid yielding duplicate errors if possible.

    async def run_non_streaming(
        self,
        messages: list[dict],
        log_context_ids: dict[str, Any],
        conversation_id: str,
    ) -> AgentResponse:
        """
        Handles the conversation loop for non-streaming responses.
        """
        tool_results_history: list[ToolResponse] = []
        depth = 0
        log_context = log_context_ids
        final_content = "No response generated."
        message_id = log_context_ids.get("message_id", f"msg_{uuid.uuid4().hex[:8]}")
        call_id = log_context_ids.get("call_id", f"run_{uuid.uuid4().hex[:8]}")
        last_llm_message = None  # Keep track of the last message from LLM

        # Set context vars for non-streaming run
        cv_token_conv = conversation_id_var.set(conversation_id)
        cv_token_msg = message_id_var.set(message_id)
        cv_token_call = call_id_var.set(call_id)

        # *** Initialize HistoryManager ***
        HistoryManager(messages, self.agent.system_prompt)

        with self.logger.with_context(**log_context):
            self.logger.info(
                f"Starting agent non-streaming run (max_depth={MAX_DEPTH})"
            )

        try:
            # Ensure system prompt is present initially
            if not any(m.get("role") == "system" for m in messages):
                messages.insert(
                    0, {"role": "system", "content": self.agent.system_prompt}
                )

            while depth < MAX_DEPTH:
                depth += 1

                openai_tools = self.agent.tool_manager.get_openai_tools()
                openai_messages = convert_to_openai_messages(messages)

                try:  # LLM Call block
                    self.logger.info(
                        f"LLM request depth {depth} (non-streaming)",
                        data={"num_tools": len(openai_tools)},
                    )
                    completion = await self.agent.llm_service.create_completion(
                        messages=openai_messages,
                        model=self.agent.llm_config.get("model"),
                        temperature=self.agent.llm_config.get("temperature", 0.2),
                        tools=openai_tools,
                        tool_choice="auto" if openai_tools else None,
                    )
                    if not completion.choices:
                        raise ValueError("LLM completion response missing 'choices'.")
                    llm_message = completion.choices[0].message
                    last_llm_message = llm_message
                    usage_info = (
                        completion.usage.model_dump() if completion.usage else None
                    )
                    self.logger.debug(
                        "LLM completion received",
                        data={
                            "finish_reason": completion.choices[0].finish_reason,
                            "usage": usage_info,
                        },
                    )
                except Exception as e:
                    self.logger.error(
                        f"LLM communication error (non-streaming): {e}", exc_info=True
                    )
                    return AgentResponse(
                        content=f"LLM communication error: {e}",
                        message_id=message_id,
                        conversation_id=conversation_id,
                        error=str(e),
                        error_type=type(e).__name__,
                        tool_results=tool_results_history,
                    )

                messages.append(llm_message.model_dump(exclude_unset=True))

                if not llm_message.tool_calls:
                    final_content = (
                        llm_message.content or "Completed without text response."
                    )
                    self.logger.info("LLM finished without tool calls.")
                    break

                self.logger.info(
                    f"LLM requested {len(llm_message.tool_calls)} tool call(s)."
                )

                current_turn_results_list, any_tool_succeeded = (
                    await self._execute_tools_non_streaming(
                        llm_message.tool_calls, conversation_id
                    )
                )
                tool_results_history.extend(current_turn_results_list)

                for tool_response in current_turn_results_list:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_response.parent_call_id,
                            "content": serialize_tool_result(tool_response),
                        }
                    )

                self.logger.info(
                    f"Completed non-streaming depth {depth}. Any tool success: {any_tool_succeeded}. Continuing loop."
                )

            if depth >= MAX_DEPTH:
                if last_llm_message and last_llm_message.tool_calls:
                    self.logger.warning(
                        f"Maximum conversation depth ({MAX_DEPTH}) reached in non-streaming mode."
                    )
                    final_content = (
                        last_llm_message.content
                        or "Maximum conversation depth reached."
                    )

            agent_response = AgentResponse(
                content=final_content,
                message_id=message_id,
                tool_results=tool_results_history,
                conversation_id=conversation_id,
                error=None,
                error_type=None,
            )
            self.logger.info(
                "Agent non-streaming conversation completed.",
                data={
                    "final_content_length": len(final_content),
                    "total_tool_calls": len(tool_results_history),
                },
            )
            return agent_response

        except Exception as e:
            self.logger.exception(
                f"Error processing non-streaming turn for conversation {conversation_id}",
                exc_info=e,
                extra={
                    "conversation_id": conversation_id,
                    "master_agent_call_id": call_id,
                    "error_type": type(e).__name__,
                },
            )
            # Re-raise the exception, possibly wrapped for context
            raise FrameworkError(
                f"Failed to process non-streaming turn: {e}"
            ) from e
        finally:
            conversation_id_var.reset(cv_token_conv)
            message_id_var.reset(cv_token_msg)
            call_id_var.reset(cv_token_call)
            self.logger.debug("Exiting non-streaming finally block.")


# Optional: Register ConversationManager if needed by a framework registry
# from .registry import manager_registry # Example import
# manager_registry.register(ConversationManager)
