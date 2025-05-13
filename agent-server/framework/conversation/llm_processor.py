# import json
# import logging
# from collections.abc import AsyncGenerator, Callable
# from typing import (
#     Any,
#     cast,
#     AsyncIterator,
#     TYPE_CHECKING,
# )

# # Type hints for OpenAI objects
# from openai.types.chat import ChatCompletionMessage
# from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, ChoiceDeltaToolCall, ChoiceDelta
# import uuid

# # Pydantic models (optional, if we want to validate LLM response structure)
# from pydantic import Field, ValidationError

# from framework.models import (
#     BaseModel,
#     CallableType,
#     ChunkType,
#     ErrorOrigin,
#     MessageRole,
#     StreamingTurnResult,
#     HistoryMessage,
#     ToolRequest,
#     ToolResponse,
# )
# from framework.conversation.tool_executor import ToolExecutor
# from framework.llm_service import LLMService
# # from framework.errors import LLMProcessingError, LLMArgumentParsingError
# from framework.call_tracker import CallTracker
# from ..enhanced_logger import get_logger

# # Framework imports
# from ..llm_service import LLMService
# from ..openai_utils import (
#     create_error_chunk,  # For creating error chunks if needed directly
# )

# # Type checking to avoid circular import
# if TYPE_CHECKING:
#     from framework.conversation.conversation_manager import ConversationManager

# logger = get_logger()


# class LLMProcessor:
#     """
#     Handles interaction with the LLM service for a single turn,
#     processing the response/stream and extracting relevant information.
#     """

#     def __init__(
#         self,
#         llm_service: LLMService,
#         llm_config: dict[str, Any],
#         agent_tool_getter: Callable[[], list[dict]],  # Function to get OpenAI tools
#         context_creator: Callable[
#             ..., dict[str, Any]
#         ],  # Function to create execution context
#     ):
#         """
#         Initializes the LLMProcessor.

#         Args:
#             llm_service: An instance conforming to the LLMService protocol.
#             llm_config: Dictionary containing LLM parameters (model, temperature).
#             agent_tool_getter: A callable that returns the list of tools in OpenAI format.
#             context_creator: A callable (_create_execution_context) to generate chunk context.

#         Raises:
#             TypeError: If arguments have incorrect types.
#             ValueError: If llm_config is missing required keys or has invalid values.
#         """
#         if not isinstance(llm_service, LLMService):
#             raise TypeError("llm_service must implement the LLMService protocol.")
#         if not isinstance(llm_config, dict):
#             raise TypeError("llm_config must be a dictionary.")
#         if not callable(agent_tool_getter):
#             raise TypeError("agent_tool_getter must be callable.")
#         if not callable(context_creator):
#             raise TypeError("context_creator must be callable.")

#         # Configuration validation using Pydantic
#         try:
#             # Validate required fields using the Pydantic model.
#             # This will raise ValidationError if 'model' or 'temperature' are invalid/missing.
#             LLMProcessorConfig.model_validate(llm_config)

#             # Store the original dict, preserving any extra keys for LLMService.
#             # We now know the required fields are valid due to the check above.
#             self.llm_config = llm_config
#         except ValidationError as e:
#             logger.error(f"Invalid llm_config provided: {e}", exc_info=True)
#             raise ValueError(f"Invalid llm_config: {e}") from e

#         self.llm_service = llm_service
#         self.get_openai_tools = agent_tool_getter
#         self._create_execution_context = context_creator
#         self.logger = logger
#         logger.debug("LLMProcessor initialized.")

#     async def process_turn_non_streaming(
#         self,
#         messages: list[dict[str, Any]],
#         log_context: dict[str, str] | None = None,  # For logging context
#     ) -> tuple[ChatCompletionMessage, dict | None]:
#         """
#         Handles a single turn of non-streaming LLM interaction.

#         Args:
#             messages: The list of messages (already formatted for OpenAI).
#             log_context: Optional dictionary for structured logging context.

#         Returns:
#             Tuple: (llm_message_object, usage_info_dict)

#         Raises:
#             Exception: Propagates exceptions from the LLMService call.
#         """
#         self.logger.debug("LLMProcessor: Starting non-streaming turn.")
#         log_ctx = log_context or {}
#         openai_tools = self.get_openai_tools()
#         model = self.llm_config.get("model")
#         temperature = self.llm_config.get("temperature")

#         try:
#             with self.logger.with_context(**log_ctx):
#                 self.logger.info(
#                     "LLM request (non-streaming)",
#                     data={"num_tools": len(openai_tools), "model": model},
#                 )

#                 completion = await self.llm_service.create_completion(
#                     messages=messages,
#                     model=model,
#                     temperature=temperature,
#                     tools=openai_tools,
#                     tool_choice="auto" if openai_tools else None,
#                 )

#                 if not completion or not completion.choices:
#                     # Raise a specific error for easier catching downstream
#                     raise ValueError("LLM completion response missing or invalid.")

#                 choice = completion.choices[0]
#                 llm_message = choice.message
#                 finish_reason = choice.finish_reason
#                 usage_info = completion.usage.model_dump() if completion.usage else None

#                 self.logger.debug(
#                     "LLM completion received",
#                     data={"finish_reason": finish_reason, "usage": usage_info},
#                 )
#                 # Basic validation of returned message structure?
#                 if not hasattr(llm_message, "role"):
#                     raise ValueError("LLM message object missing 'role'.")

#                 return llm_message, usage_info

#         except Exception as e:
#             # Log the error here, but let the caller (ConversationManager) handle
#             # the creation of the final AgentResponse error.
#             self.logger.error(
#                 f"LLM communication error (non-streaming): {e}", exc_info=True
#             )
#             raise  # Re-raise the original exception

#     async def process_turn_streaming(
#         self,
#         messages: list[dict[str, Any]],
#         log_context: dict[str, str] | None,
#         master_agent_name: str,
#         master_agent_execution_id: str,
#     ) -> AsyncGenerator[dict[str, Any] | StreamingTurnResult, None]:
#         """
#         Handles a single turn of streaming LLM interaction.

#         Yields:
#             Processed chunk dictionaries ready for the stream consumer.
#             The *final* yield will be a `StreamingTurnResult` object containing
#             metadata about the completed turn.

#         Args:
#             messages: The list of messages (already formatted for OpenAI).
#             log_context: Optional dictionary for structured logging context.
#             master_agent_name: Name of the primary agent for context creation.
#             master_agent_execution_id: Execution ID of the primary agent run for context creation.

#         Raises:
#             Exception: Propagates exceptions from the LLMService stream initiation or iteration.
#         """
#         self.logger.debug("LLMProcessor: Starting streaming turn.")
#         log_ctx = log_context or {}
#         openai_tools = self.get_openai_tools()
#         model = self.llm_config.get("model")
#         temperature = self.llm_config.get("temperature")

#         # Per-turn state initialization
#         aggregated_content = ""
#         # --- Key pending calls by index (int) ---
#         pending_tool_calls: dict[int, dict[str, Any]] = {}
#         # --- Stores the final, validated tool calls ---
#         parsed_tool_calls: dict[str, dict[str, str]] = {}
#         # --- Stores errors encountered during processing ---
#         parsing_errors: dict[str, str] = {} # Keyed by final ID if known, otherwise placeholder
#         final_finish_reason: str | None = None

#         try:
#             with self.logger.with_context(**log_ctx):
#                 self.logger.info(
#                     "LLM stream request",
#                     data={"num_tools": len(openai_tools), "model": model},
#                 )

#                 stream = self.llm_service.create_stream(
#                     messages=messages,
#                     model=model,
#                     temperature=temperature,
#                     tools=openai_tools,
#                     tool_choice="auto" if openai_tools else None,
#                 )

#                 self.logger.debug("Starting LLM stream processing loop...")
#                 async for chunk in stream:
#                     if not isinstance(chunk, ChatCompletionChunk) or not chunk.choices:
#                         # Log unexpected chunk format but continue if possible
#                         self.logger.warning(
#                             f"Received unexpected chunk format: {type(chunk)}"
#                         )
#                         continue

#                     choice = chunk.choices[0]
#                     delta = choice.delta
#                     current_finish_reason = choice.finish_reason

#                     # Capture the finish reason
#                     if current_finish_reason:
#                         final_finish_reason = current_finish_reason
#                         self.logger.debug(f"Captured final finish reason: {final_finish_reason}")

#                     # --- Process Content Delta ---
#                     if delta.content:
#                         aggregated_content += delta.content
#                         # --- Yield CONTENT chunk immediately ---
#                         content_chunk = {
#                             "type": ChunkType.CONTENT,
#                             "role": MessageRole.ASSISTANT,
#                             "content": delta.content,
#                             "execution_context": self._create_execution_context(
#                                 parent_execution_id=master_agent_execution_id,
#                                 chunk_type=ChunkType.CONTENT,
#                                 callable_type=CallableType.LLM_CONTENT,
#                             ),
#                         }
#                         yield content_chunk

#                     # --- Process Tool Call Deltas (Accumulate & Yield Start) ---
#                     if delta.tool_calls:
#                         for tool_call_chunk in delta.tool_calls:
#                             index = tool_call_chunk.index

#                             # --- Get or Create Pending Tool Call by INDEX ---
#                             if index not in pending_tool_calls:
#                                 pending_tool_calls[index] = {
#                                     "id": None,
#                                     "name": None,
#                                     "args_chunks": [],
#                                     # "start_yielded": False, # No longer needed
#                                 }
#                                 self.logger.debug(f"Started pending tool call at index {index}")

#                             pending_call = pending_tool_calls[index]

#                             # --- Store ID if received ---
#                             if tool_call_chunk.id:
#                                 if pending_call["id"] is None:
#                                     pending_call["id"] = tool_call_chunk.id
#                                     self.logger.debug(f"Received tool ID '{pending_call['id']}' for index {index}")
#                                 elif pending_call["id"] != tool_call_chunk.id:
#                                     self.logger.warning(
#                                         f"Received inconsistent tool ID for index {index}. "
#                                         f"Original: '{pending_call['id']}', New: '{tool_call_chunk.id}'. Ignoring new ID."
#                                     )

#                             # --- Store Name if received ---
#                             if tool_call_chunk.function and tool_call_chunk.function.name:
#                                 if pending_call["name"] is None:
#                                     pending_call["name"] = tool_call_chunk.function.name
#                                     self.logger.debug(f"Received tool name '{pending_call['name']}' for index {index}")
#                                 elif pending_call["name"] != tool_call_chunk.function.name:
#                                     self.logger.warning(
#                                         f"Received inconsistent tool name for index {index}. "
#                                         f"Original: '{pending_call['name']}', New: '{tool_call_chunk.function.name}'. Ignoring new name."
#                                     )

#                             # --- Append Argument Chunks ---
#                             if tool_call_chunk.function and tool_call_chunk.function.arguments:
#                                 pending_call["args_chunks"].append(tool_call_chunk.function.arguments)

#             # --- End of Stream Loop ---
#             self.logger.debug("LLM stream processing loop finished.")

#             # --- Post-Loop Processing: Finalize Pending Tool Calls ---
#             self.logger.debug(f"Finalizing {len(pending_tool_calls)} pending tool calls.")
#             for index, pending_call in pending_tool_calls.items():
#                 final_id = pending_call.get("id")
#                 tool_name = pending_call.get("name")
#                 args_chunks = pending_call.get("args_chunks", [])

#                 # --- Validation: Check if ID and Name were received ---
#                 error_key_or_id = final_id if final_id else f"error_idx_{index}_{uuid.uuid4().hex[:4]}"
#                 if not final_id or not tool_name:
#                     # This error handling for missing ID/Name remains the same
#                     error_message = (
#                         f"Tool call at index {index} finished stream without receiving ID." if not final_id else
#                         f"Tool call with ID {final_id} (index {index}) finished stream without receiving a name."
#                     )
#                     self.logger.error(error_message)
#                     parsing_errors[error_key_or_id] = json.dumps({
#                         "error": error_message,
#                         "index": index,
#                         "id_received": final_id,
#                         "name_received": tool_name
#                     })
#                     # Optionally yield an ERROR chunk here if desired
#                     continue # Cannot proceed without ID and Name

#                 # --- Assemble Argument String (No Parsing Here) ---
#                 args_str = "".join(args_chunks)
#                 self.logger.debug(f"Assembled argument string for tool call {final_id} ('{tool_name}'). Length: {len(args_str)}")

#                 # --- Add to final results for StreamingTurnResult (Store raw string) ---
#                 # ToolExecutor will handle the actual parsing and validation later.
#                 parsed_tool_calls[final_id] = {"name": tool_name, "args_str": args_str}

#             # --- End of Post-Loop Processing ---

#         except Exception as e:
#             # Catch errors during stream initiation or iteration
#             self.logger.error(f"Error during LLM stream processing: {e}", exc_info=True)
#             raise # Propagate the error

#         finally:
#             # --- Final Yield of Results ---
#             self.logger.debug("Yielding final StreamingTurnResult.")
#             final_result = StreamingTurnResult(
#                 aggregated_content=aggregated_content,
#                 tool_calls=parsed_tool_calls, # Contains {id: {"name": name, "args_str": raw_args_string}}
#                 finish_reason=final_finish_reason,
#                 parsing_errors=parsing_errors # Now only contains errors for missing ID/Name
#             )
#             yield final_result
#             self.logger.debug("LLMProcessor streaming turn fully complete.")


# # --- Internal Configuration Model ---


# class LLMProcessorConfig(BaseModel):
#     """Internal validation model for LLM configuration."""

#     model: str = Field(..., min_length=1)
#     temperature: float = Field(..., ge=0.0, le=2.0)
#     # Allow other keys potentially used by LLMService implementation
#     model_config = {"extra": "allow"}
