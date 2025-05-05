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
                f"SP[{self.parent_llm_tool_call_id}]: Starting stream processing for {self.sub_agent_name} ({self.sub_agent_execution_id})"
            )
            # Define ONLY the keys accepted by _create_execution_context for base context
            sub_agent_base_context_info = {
                "sub_agent_name": self.sub_agent_name,
                "execution_id": self.sub_agent_execution_id, # This is accepted, might be overridden by sub_agent_execution_id param later
            }

            async for chunk in gen:
                forward_chunk = None

                if not isinstance(chunk, dict):
                    self.logger.warning(
                        f"[Processor] Received non-dict chunk from {self.sub_agent_name}: {chunk}"
                    )
                    raw_chunk_context = self._create_execution_context(
                        parent_execution_id=self.master_agent_execution_id,
                        chunk_type=ChunkType.SUB_AGENT_RAW_CHUNK,
                        **sub_agent_base_context_info,
                    )
                    forward_chunk = {
                        "type": ChunkType.SUB_AGENT_RAW_CHUNK,  # Use Enum
                        "role": MessageRole.ASSISTANT,  # Or derive if possible? Defaulting to assistant
                        "chunk": chunk,
                        "execution_context": raw_chunk_context,
                    }
                else:
                    chunk_type = chunk.get("type")

                    # Explicitly handle known chunk types
                    if chunk_type in [
                        ChunkType.CONTENT.value,
                        ChunkType.TOOL_START.value,
                        ChunkType.TOOL_END.value,
                        ChunkType.ERROR.value,
                    ]:
                        forward_chunk = chunk.copy()

                        # --- Update internal state ---
                        if chunk_type == ChunkType.CONTENT.value:
                            self.aggregated_content += chunk.get("content", "")
                        elif chunk_type == ChunkType.ERROR.value:
                            self.internal_error_encountered = True
                            if self.internal_error_details is None:
                                self.internal_error_details = chunk.get(
                                    "error", {"message": "Unknown sub-agent error"}
                                )

                        # --- Create context for forwarded chunk ---
                        # Determine nested type based on Enum values
                        nested_callable_type_str = chunk.get(
                            "execution_context", {}
                        ).get("callable_type")
                        try:
                            nested_callable_type_enum = (
                                CallableType(nested_callable_type_str)
                                if nested_callable_type_str
                                else CallableType.TOOL # Default for tool chunks
                            )
                        except ValueError:
                            nested_callable_type_enum = CallableType.UNKNOWN

                        nested_tool_name = None
                        nested_llm_tool_call_id = None
                        if chunk_type in [
                            ChunkType.TOOL_START.value,
                            ChunkType.TOOL_END.value,
                            ChunkType.ERROR.value,
                        ]:
                            nested_tool_name = chunk.get("name")
                            nested_llm_tool_call_id = chunk.get("tool_call_id") # Use tool_call_id for llm_tool_call_id context
                        elif chunk_type == ChunkType.CONTENT.value:
                            nested_callable_type_enum = (
                                CallableType.LLM_CONTENT # Specific type for sub-agent content
                            )

                        forward_chunk["execution_context"] = (
                            self._create_execution_context(
                                parent_execution_id=self.sub_agent_execution_id,
                                chunk_type=chunk_type,
                                tool_name=nested_tool_name,
                                llm_tool_call_id=nested_llm_tool_call_id,
                                callable_type=nested_callable_type_enum,
                                sub_agent_name=self.sub_agent_name,
                                sub_agent_execution_id=self.sub_agent_execution_id,
                            )
                        )
                    # Add specific handling for stream_start
                    elif chunk_type == ChunkType.STREAM_START.value:
                        self.logger.debug(f"Forwarding stream_start chunk from sub-agent {self.sub_agent_name}")
                        forward_chunk = chunk.copy()
                        forward_chunk["execution_context"] = (
                            self._create_execution_context(
                                parent_execution_id=self.sub_agent_execution_id,
                                chunk_type=chunk_type,
                                callable_type=CallableType.SUB_AGENT_META,
                                sub_agent_name=self.sub_agent_name,
                                sub_agent_execution_id=self.sub_agent_execution_id,
                            )
                        )
                    else:
                        # Handle unknown chunk types (keep the warning for truly unknown types)
                        self.logger.warning(
                            f"Forwarding unknown chunk type '{chunk_type}' from sub-agent {self.sub_agent_name}"
                        )
                        forward_chunk = chunk.copy()  # Forward as-is for now
                        forward_chunk["execution_context"] = (
                            self._create_execution_context(
                                parent_execution_id=self.master_agent_execution_id,
                                chunk_type=chunk_type,
                                callable_type=CallableType.UNKNOWN,
                                **sub_agent_base_context_info, # Now safe
                            )
                        )

                if forward_chunk:
                    try:
                        await self.queue.put(forward_chunk)  # Use self.queue set in __init__
                    except Exception as q_e:
                        self.logger.error(
                            f"[Processor] Failed to put intermediate chunk on queue: {q_e}"
                        )
                        # Decide if this should stop processing? For now, log and continue.

            self.stream_processed_successfully = True  # Mark as successful iteration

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
                        success=True, aggregated_content=self.aggregated_content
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
