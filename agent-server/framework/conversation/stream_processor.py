from asyncio import Queue
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

# Framework imports
from ..enhanced_logger import get_logger
from ..models import BaseModel, CallableType, ChunkType, MessageRole

# Type checking to avoid circular import
if TYPE_CHECKING:
    from collections.abc import AsyncGenerator as AsyncGeneratorABC

    from ..call_tracker import CallTracker

logger = get_logger()


class SubAgentFinalStatus(BaseModel):
    """Data structure to return final status from SubAgentStreamProcessor."""

    success: bool
    aggregated_content: str | None = None
    error_message: str | None = None
    error_type: str | None = None


class SubAgentStreamProcessor:
    """
    Handles the iteration and forwarding of a sub-agent's output stream.
    It adds parent context to chunks and forwards them to the parent queue.
    It ALSO determines the final status of the sub-agent call based on its output
    and puts a final tool_end or error chunk on the queue for the parent.
    """

    def __init__(
        self,
        parent_llm_tool_call_id: str,
        sub_agent_name: str,
        sub_agent_execution_id: str,
        master_agent_name: str,
        master_agent_execution_id: str,
        agent_call_tracker: "CallTracker",
        context_creator: callable,
        queue: Queue,
    ):
        self.parent_llm_tool_call_id = parent_llm_tool_call_id
        self.sub_agent_name = sub_agent_name
        self.sub_agent_execution_id = sub_agent_execution_id
        self.master_agent_name = master_agent_name
        self.master_agent_execution_id = master_agent_execution_id
        self.agent_call_tracker = agent_call_tracker
        self._create_execution_context = context_creator
        self.logger = logger
        self.queue = queue
        # --- State variables to track sub-agent execution ---
        self.aggregated_content: str = ""
        self.internal_error_encountered: bool = False
        self.internal_error_details: dict[str, Any] | None = None
        self.stream_processed_successfully: bool = False
        self.forwarded_content_chunks = set()  # Track content we've already forwarded
        # ---------------------------------------------------

    async def process_stream(
        self,
        gen: "AsyncGeneratorABC",
    ) -> SubAgentFinalStatus:  # Modify return type
        """
        Iterates through the sub-agent stream, adds context, forwards intermediate chunks.
        Determines and returns the final status of the sub-agent execution.
        Updates CallTracker for the sub-agent call.
        """
        # Reset state for this run
        self.aggregated_content = ""
        self.internal_error_encountered = False
        self.internal_error_details = None
        self.stream_processed_successfully = False
        final_status: SubAgentFinalStatus | None = None  # Variable to hold return value

        try:
            self.logger.debug(
                f"SP[{self.parent_llm_tool_call_id}]: Starting stream processing for sub-agent '{self.sub_agent_name}' (SubAgentExecID: {self.sub_agent_execution_id})"
            )

            async for sub_agent_original_chunk in gen:
                if isinstance(sub_agent_original_chunk, dict) and sub_agent_original_chunk.get("type") in ["tool_start", "tool_end"]:
                    self.logger.info(f"RAW SUB_AGENT_CHUNK received by StreamProcessor: {sub_agent_original_chunk}")
                forward_chunk = None

                if not isinstance(sub_agent_original_chunk, dict):
                    self.logger.warning(
                        f"[Processor] Received non-dict chunk from {self.sub_agent_name}: {sub_agent_original_chunk}"
                    )
                    # Create a simple context for this raw chunk
                    raw_chunk_context = self._create_execution_context(
                        parent_execution_id=self.sub_agent_execution_id,
                        chunk_type=ChunkType.SUB_AGENT_RAW_CHUNK,
                        callable_type=CallableType.UNKNOWN,
                        sub_agent_name=self.sub_agent_name,
                        sub_agent_execution_id=self.sub_agent_execution_id, # Overall execution ID of the sub-agent
                    )
                    forward_chunk = {
                        "type": ChunkType.SUB_AGENT_RAW_CHUNK,
                        "role": MessageRole.ASSISTANT,
                        "chunk": sub_agent_original_chunk,
                        "execution_context": raw_chunk_context,
                    }
                else:
                    original_chunk_type_str = sub_agent_original_chunk.get("type")
                    try:
                        original_chunk_type = ChunkType(original_chunk_type_str) if original_chunk_type_str else None
                    except ValueError:
                        original_chunk_type = None # Unknown to our Enum

                    forward_chunk = sub_agent_original_chunk.copy()

                    # This is the context *as yielded by the sub-agent for its own event*
                    sub_agent_event_context = sub_agent_original_chunk.get("execution_context") if isinstance(sub_agent_original_chunk.get("execution_context"), dict) else {}

                    # Prepare the new execution_context for the FORWARDED chunk
                    new_forwarded_execution_context = {}

                    # 1. Populate with details from the sub-agent's own event context
                    # This is where the sub-agent's internal IDs are preserved
                    new_forwarded_execution_context["agent_name"] = sub_agent_event_context.get("agent_name", self.sub_agent_name)
                    original_tool_name = sub_agent_event_context.get("tool_name", sub_agent_original_chunk.get("name"))
                    new_forwarded_execution_context["tool_name"] = original_tool_name
                    
                    # --- Enhanced Logging for ID sourcing ---
                    id_from_sub_context = sub_agent_event_context.get("tool_call_id")
                    id_from_chunk_top_level = sub_agent_original_chunk.get("tool_call_id")
                    
                    chosen_sub_internal_tool_call_id = id_from_sub_context if id_from_sub_context is not None else id_from_chunk_top_level

                    if original_chunk_type_str in ["tool_start", "tool_end"]:
                        self.logger.info(
                            f"SubAgentStreamProcessor - ID Sourcing for sub-tool '{original_tool_name}':\n"
                            f"  ID from sub_agent_event_context.tool_call_id: {id_from_sub_context}\n"
                            f"  ID from sub_agent_original_chunk.tool_call_id (top-level): {id_from_chunk_top_level}\n"
                            f"  ==> Chosen sub_internal_tool_call_id for context: {chosen_sub_internal_tool_call_id}"
                        )
                    # --- End Enhanced Logging ---

                    new_forwarded_execution_context["tool_call_id"] = chosen_sub_internal_tool_call_id
                    
                    new_forwarded_execution_context["execution_id"] = sub_agent_event_context.get("execution_id") # Sub-agent's internal CallTracker ID for its tool
                    new_forwarded_execution_context["callable_type"] = sub_agent_event_context.get("callable_type")
                    # Preserve any other relevant fields from sub_agent_event_context if needed by frontend

                    # 2. Augment with Master Agent / Parent Invocation details
                    new_forwarded_execution_context["master_invoking_tool_call_id"] = self.parent_llm_tool_call_id # Master's ID for calling THIS sub-agent
                    new_forwarded_execution_context["master_invoking_agent_name"] = self.master_agent_name
                    new_forwarded_execution_context["sub_agent_tool_name_as_called_by_master"] = self.sub_agent_name # e.g. "SalesforceAgent"
                    new_forwarded_execution_context["sub_agent_overall_execution_id"] = self.sub_agent_execution_id # Master's CallTracker ID for running this sub-agent

                    forward_chunk["execution_context"] = new_forwarded_execution_context

                    # Logging to verify context being sent
                    # if original_chunk_type_str in ["tool_start", "tool_end"]:
                    #    self.logger.info(f"FORWARDING SUB_AGENT CHUNK: type={original_chunk_type_str}, name={forward_chunk.get('name')}, master_tool_call_id_for_sub_agent={self.parent_llm_tool_call_id}, context_being_sent={new_forwarded_execution_context}")

                    # Update processor's internal state based on original chunk type
                    if original_chunk_type == ChunkType.CONTENT:
                        content = sub_agent_original_chunk.get("content", "")
                        content_hash = hash(content)  # Simple hash to identify duplicates
                        
                        # Only process and forward if we haven't seen this exact content
                        if content_hash not in self.forwarded_content_chunks:
                            # Add to set of forwarded chunks to avoid duplicates
                            self.forwarded_content_chunks.add(content_hash)
                            
                            # Still aggregate for use in tracker, but DON'T use this 
                            # for the final tool_end response
                            self.aggregated_content += content
                            
                            # Forward the chunk as-is, keeping each thought separate
                            if forward_chunk:
                                await self.queue.put(forward_chunk)
                    elif original_chunk_type == ChunkType.ERROR:
                        self.internal_error_encountered = True
                        if self.internal_error_details is None:
                            self.internal_error_details = sub_agent_original_chunk.get("error", {"message": "Unknown sub-agent error"})
                    
                    # No specific handling needed for sub-agent's stream_start/end here for forwarding,
                    # as the parent ToolExecutor handles the overall stream lifecycle for the sub-agent *tool call*.
                    # If a sub-agent itself yields these, they will be forwarded with the modified context.

                if forward_chunk:
                    try:
                        await self.queue.put(forward_chunk)
                    except Exception as q_e:
                        self.logger.error(f"[Processor] Failed to put intermediate chunk on queue: {q_e}")
            
            self.stream_processed_successfully = True

        except Exception as stream_e:
            # Handle stream iteration error
            self.logger.error(
                f"[Processor] Error iterating stream for '{self.sub_agent_name}': {stream_e}",
                exc_info=True,
            )
            err_msg = f"Sub-agent stream iteration error: {stream_e}"
            self.internal_error_encountered = True
            if self.internal_error_details is None:
                self.internal_error_details = {
                    "message": err_msg,
                    "type": "SUBAGENT_ITERATION_ERROR",
                }
            # Update tracker immediately on iteration error
            if self.sub_agent_execution_id in self.agent_call_tracker.active_calls:
                self.agent_call_tracker.end_call(
                    execution_id=self.sub_agent_execution_id,
                    error=f"IterationError: {stream_e}",
                )
            # Note: No need to put an error chunk here; ToolExecutor will handle it based on return status

        finally:
            # --- Determine Final Status and Update Tracker ---
            final_call_status_error = None

            if not self.stream_processed_successfully:
                # Iteration failed
                error_summary = self.internal_error_details or {
                    "message": "Sub-agent stream iteration failed unexpectedly.",
                    "type": "SUBAGENT_ITERATION_ERROR",
                }
                error_message = error_summary.get("message", "Unknown iteration error")
                error_type = error_summary.get("type", "SUBAGENT_ITERATION_ERROR")
                final_status = SubAgentFinalStatus(
                    success=False, error_message=error_message, error_type=error_type
                )
                final_call_status_error = error_message  # Already set above for tracker
                self.logger.warning(
                    f"SP[{self.parent_llm_tool_call_id}]: Sub-agent {self.sub_agent_name} finished: Iteration FAILED."
                )
            else:
                # Iteration succeeded, check for internal errors reported via chunks
                if self.internal_error_encountered:
                    error_summary = self.internal_error_details or {
                        "message": "Sub-agent reported an internal error during stream.",
                        "type": "SUBAGENT_INTERNAL_ERROR",
                    }
                    error_message = error_summary.get(
                        "message", "Unknown internal error"
                    )
                    error_type = error_summary.get("type", "SUBAGENT_INTERNAL_ERROR")
                    final_status = SubAgentFinalStatus(
                        success=False,
                        error_message=error_message,
                        error_type=error_type,
                    )
                    final_call_status_error = error_message
                    self.logger.warning(
                        f"SP[{self.parent_llm_tool_call_id}]: Sub-agent {self.sub_agent_name} finished: Iteration OK, but internal ERROR reported."
                    )
                else:
                    # Iteration succeeded, no internal errors reported
                    final_status = SubAgentFinalStatus(
                        success=True,
                        # Only include an empty string since we've already forwarded all content chunks
                        aggregated_content=""
                    )
                    self.logger.debug(
                        f"SP[{self.parent_llm_tool_call_id}]: Sub-agent {self.sub_agent_name} finished: Iteration SUCCESSFUL."
                    )

            # Update Call Tracker if not already ended due to iteration error
            if self.sub_agent_execution_id in self.agent_call_tracker.active_calls:
                if final_call_status_error:
                    self.agent_call_tracker.end_call(
                        execution_id=self.sub_agent_execution_id,
                        error=final_call_status_error,
                    )
                else:
                    # Succeeded
                    tracker_result = {
                        "status": "completed",
                        "content_preview": (self.aggregated_content or "")[:100],
                    }
                    self.agent_call_tracker.end_call(
                        execution_id=self.sub_agent_execution_id,
                        result=tracker_result
                    )

            # Ensure final_status is set (should always be by logic above)
            if final_status is None:
                self.logger.error(
                    f"SP[{self.parent_llm_tool_call_id}]: Logic error - final_status not set for sub-agent {self.sub_agent_name}. Defaulting to failure."
                )
                final_status = SubAgentFinalStatus(
                    success=False,
                    error_message="Unknown processing error",
                    error_type="PROCESSOR_LOGIC_ERROR",
                )

            self.logger.debug(
                f"SP[{self.parent_llm_tool_call_id}]: Returning final status: {final_status.model_dump()}"
            )
            return final_status  # Return the determined status
