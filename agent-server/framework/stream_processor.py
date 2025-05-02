import asyncio
import json
from asyncio import Queue
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

# Framework imports
from .enhanced_logger import get_logger, LogEventType, conversation_id_var
from .openai_utils import create_error_chunk
from .utils.serialization import serialize_tool_result
# Removed: from .request_tracer import tracer

# Type checking to avoid circular import
if TYPE_CHECKING:
    from collections.abc import AsyncGenerator as AsyncGeneratorABC
    from .call_tracker import CallTracker

logger = get_logger()

class SubAgentStreamProcessor:
    """
    Handles the iteration and forwarding of a sub-agent's output stream.
    It adds parent context to chunks and forwards them to the parent queue.
    It ALSO determines the final status of the sub-agent call based on its output
    and puts a final tool_end or error chunk on the queue for the parent.
    """
    def __init__(
        self,
        parent_tool_call_id: str,
        sub_agent_name: str,
        sub_agent_call_id: str,
        master_agent_name: str,
        master_agent_call_id: str,
        agent_call_tracker: 'CallTracker',
        context_creator: callable,
        queue: Queue,
        # results_for_history_ref: Dict[str, str] # Pass the history dict by reference
    ):
        self.parent_tool_call_id = parent_tool_call_id
        self.sub_agent_name = sub_agent_name
        self.sub_agent_call_id = sub_agent_call_id
        self.master_agent_name = master_agent_name
        self.master_agent_call_id = master_agent_call_id
        self.agent_call_tracker = agent_call_tracker
        self._create_execution_context = context_creator
        # self.results_for_history = results_for_history_ref # Store reference
        self.logger = logger
        self.queue = queue
        # --- State variables to track sub-agent execution ---
        self.aggregated_content: str = ""
        self.internal_error_encountered: bool = False
        self.internal_error_details: Optional[Dict[str, Any]] = None
        self.stream_processed_successfully: bool = False
        # ---------------------------------------------------


    async def process_stream(
        self,
        gen: 'AsyncGeneratorABC',
        # queue: Queue # Pass queue here or store in init
    ):
        """
        Iterates through the sub-agent stream, adds context, forwards chunks,
        handles iteration errors, determines final status, puts final chunk,
        and puts the final sentinel.
        """
        # Reset state for this run
        self.aggregated_content = ""
        self.internal_error_encountered = False
        self.internal_error_details = None
        self.stream_processed_successfully = False

        try:
            self.logger.debug(f"SP[{self.parent_tool_call_id}]: Starting to process stream for sub-agent {self.sub_agent_name} ({self.sub_agent_call_id})")
            sub_agent_base_context_info = {
                "master_agent_name": self.master_agent_name,
                "sub_agent_name": self.sub_agent_name,
                "sub_agent_call_id": self.sub_agent_call_id,
                "parent_agent_name": self.master_agent_name,
                "parent_tool_call_id": self.parent_tool_call_id,
            }

            async for chunk in gen:
                forward_chunk = None
                original_chunk_context = None # Store context from the sub-agent's chunk

                if not isinstance(chunk, dict):
                    self.logger.warning(f"[Processor] Received non-dict chunk from {self.sub_agent_name}: {chunk}")
                    raw_chunk_context = self._create_execution_context(
                        master_agent_call_id=self.master_agent_call_id,
                        chunk_type="sub_agent_raw_chunk",
                        **sub_agent_base_context_info
                    )
                    forward_chunk = {
                        "type": "sub_agent_raw_chunk", "chunk": chunk, "role": "assistant",
                        "execution_context": raw_chunk_context
                    }
                else:
                    chunk_type = chunk.get("type")
                    if chunk_type in ["stream_start", "stream_end"]: continue

                    forward_chunk = chunk.copy()

                    # --- Update internal state ---
                    if chunk_type == "content": self.aggregated_content += chunk.get("content", "")
                    elif chunk_type == "error":
                        self.internal_error_encountered = True
                        if self.internal_error_details is None:
                            self.internal_error_details = chunk.get("error", {"message": "Unknown sub-agent error"})
                    # ---------------------------

                    # --- Create context for forwarded chunk ---
                    nested_callable_type = 'sub_agent_content'; nested_tool_name = None; nested_tool_call_id = None
                    if chunk_type in ["tool_start", "tool_end", "error"]:
                        nested_tool_name = chunk.get("name")
                        nested_tool_call_id = chunk.get("tool_call_id")
                        nested_callable_type = chunk.get("execution_context", {}).get("callable_type", 'tool')
                    elif chunk_type == "content": nested_callable_type = 'sub_agent_content'

                    forward_chunk["execution_context"] = self._create_execution_context(
                        master_agent_call_id=self.master_agent_call_id,
                        chunk_type=chunk_type,
                        tool_name=nested_tool_name,
                        tool_call_id=nested_tool_call_id,
                        callable_type=nested_callable_type,
                        **sub_agent_base_context_info
                    )

                if forward_chunk:
                    # Removed the verbose per-chunk forwarding log
                    # self.logger.debug(f"[Processor] Forwarding chunk from {self.sub_agent_name}: Type: {forward_chunk.get('type', 'N/A')}")
                    await self.queue.put(forward_chunk)

            self.stream_processed_successfully = True

        except Exception as stream_e:
            self.logger.error(f"[Processor] Error iterating stream for '{self.sub_agent_name}' (ID: {self.parent_tool_call_id}, CallID: {self.sub_agent_call_id}): {stream_e}", exc_info=True)
            err_msg = f"Sub-agent stream iteration error: {stream_e}"
            self.internal_error_encountered = True
            if self.internal_error_details is None:
                self.internal_error_details = {"message": err_msg, "type": "SUBAGENT_ITERATION_ERROR"}
            if self.sub_agent_call_id in self.agent_call_tracker.active_calls:
                 self.agent_call_tracker.end_call(call_id=self.sub_agent_call_id, error=f"IterationError: {stream_e}")

            iteration_error_chunk = create_error_chunk(tool_call_id=self.parent_tool_call_id, error_message=err_msg)
            
            # Define context info dictionary (needed for the call below)
            sub_agent_base_context_info = {
                "master_agent_name": self.master_agent_name, 
                "sub_agent_name": self.sub_agent_name,
                "sub_agent_call_id": self.sub_agent_call_id,
                "parent_agent_name": self.master_agent_name, 
                "parent_tool_call_id": self.parent_tool_call_id,
            }

            iteration_error_chunk["execution_context"] = self._create_execution_context(
                master_agent_call_id=self.master_agent_call_id,
                chunk_type="error", tool_name=self.sub_agent_name, tool_call_id=self.parent_tool_call_id,
                execution_call_id=self.sub_agent_call_id, callable_type="sub_agent", error_origin="iteration",
                **sub_agent_base_context_info
            )
            iteration_error_chunk["error"]["type"] = "SUBAGENT_ITERATION_ERROR"
            iteration_error_chunk["name"] = self.sub_agent_name
            try: await self.queue.put(iteration_error_chunk)
            except Exception as q_e: self.logger.error(f"[Processor] Failed to put iteration error chunk on queue for {self.sub_agent_name}: {q_e}")

        finally:
            self.logger.debug(f"SP[{self.parent_tool_call_id}]: Entering finally block. Stream processed successfully: {self.stream_processed_successfully}, Aggregated content length: {len(self.aggregated_content)}")
            final_status_chunk = None
            final_call_status_error = None # Track final error status for call tracker

            # Base context, copy before modifying chunk_type
            base_final_context = self._create_execution_context(
                 master_agent_name=self.master_agent_name, master_agent_call_id=self.master_agent_call_id,
                 chunk_type="tool_end", # Default type
                 tool_name=self.sub_agent_name, tool_call_id=self.parent_tool_call_id,
                 execution_call_id=self.sub_agent_call_id, callable_type="sub_agent",
                 sub_agent_name=self.sub_agent_name, sub_agent_call_id=self.sub_agent_call_id,
                 parent_agent_name=self.master_agent_name, parent_tool_call_id=self.parent_tool_call_id
            )

            # --- Simplified Final Status Logic ---

            # Case 1: Stream iteration itself failed
            if not self.stream_processed_successfully:
                error_summary = self.internal_error_details or {"message": "Sub-agent stream iteration failed unexpectedly.", "type": "SUBAGENT_ITERATION_ERROR"}
                error_message = error_summary.get("message", "Unknown iteration error")
                error_type = error_summary.get("type", "SUBAGENT_ITERATION_ERROR")

                final_status_chunk = create_error_chunk(tool_call_id=self.parent_tool_call_id, error_message=error_message)
                final_status_chunk["name"] = self.sub_agent_name
                final_status_chunk["error"]["type"] = error_type
                final_status_chunk["execution_context"] = base_final_context.copy()
                final_status_chunk["execution_context"]["chunk_type"] = "error" # Ensure context reflects error
                final_call_status_error = error_message
                self.logger.error(f"[Processor] Sub-agent {self.sub_agent_name} stream iteration failed: {error_message}")

            # Case 2: Stream iteration succeeded
            else: # self.stream_processed_successfully is True
                if self.aggregated_content:
                    # Succeeded with final content
                    final_content_obj = {"result": self.aggregated_content, "status": "completed"}
                    final_status_chunk = {
                        "type": "tool_end", "role": "tool",
                        "tool_call_id": self.parent_tool_call_id, "name": self.sub_agent_name,
                        "content": serialize_tool_result(final_content_obj, self.sub_agent_name),
                        "execution_context": base_final_context # Use the default context (type: tool_end)
                    }
                    self.logger.debug(f"[Processor] Sub-agent {self.sub_agent_name} completed successfully with final content.")
                else:
                    # Succeeded without final content
                    final_content_obj = {"result": None, "status": "completed_no_content"}
                    final_status_chunk = {
                        "type": "tool_end", "role": "tool",
                        "tool_call_id": self.parent_tool_call_id, "name": self.sub_agent_name,
                        "content": serialize_tool_result(final_content_obj, self.sub_agent_name),
                        "execution_context": base_final_context # Use the default context (type: tool_end)
                    }
                    self.logger.debug(f"[Processor] Sub-agent {self.sub_agent_name} completed successfully without generating final content.")

            # --- Update Call Tracker based on the final determined status ---
            if self.sub_agent_call_id in self.agent_call_tracker.active_calls:
                if final_call_status_error: # This is only set if iteration failed (Case 1)
                    self.agent_call_tracker.end_call(call_id=self.sub_agent_call_id, error=final_call_status_error)
                else: # Stream succeeded (Case 2)
                    try:
                        final_content_parsed = json.loads(final_status_chunk.get("content", "{}"))
                        tracker_result = final_content_parsed # Store {result:..., status:...}
                    except:
                        tracker_result = {"status": "completed_parsing_error"}
                    self.agent_call_tracker.end_call(call_id=self.sub_agent_call_id, result=tracker_result)

            # --- Put Final Status Chunk and Sentinel ---
            if final_status_chunk:
                self.logger.debug(f"[Processor] Putting final status chunk for sub-agent {self.sub_agent_name} (ID: {self.parent_tool_call_id}): Type: {final_status_chunk.get('type')}")
                try:
                    await self.queue.put(final_status_chunk)
                except Exception as q_e:
                    self.logger.error(f"[Processor] Failed to put final status chunk on queue for {self.sub_agent_name}: {q_e}")
            else:
                 # This fallback should ideally not be hit now
                 self.logger.error(f"[Processor] No final status chunk determined for sub-agent {self.sub_agent_name} (ID: {self.parent_tool_call_id}). This indicates an issue.")
                 # Optionally, send a generic error chunk here?

            self.logger.debug(f"[Processor] Sub-agent stream processing finished for {self.sub_agent_name} (ID: {self.parent_tool_call_id}). Processed successfully: {self.stream_processed_successfully}. Putting sentinel.")
            try:
                await self.queue.put(None)
            except Exception as q_e:
                 self.logger.error(f"[Processor] Failed to put final sentinel on queue for {self.sub_agent_name}: {q_e}")

    # REMOVED _finalize_stream method - logic moved into finally block above
