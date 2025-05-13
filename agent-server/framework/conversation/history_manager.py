# import json
# from typing import Any, Literal

# # Pydantic imports
# from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

# # Framework imports (adjust path as necessary if logger/utils are needed directly)
# # Assuming logger might be useful here
# from ..enhanced_logger import get_logger
# from ..openai_utils import convert_to_openai_messages  # Utility for formatting

# logger = get_logger()

# # --- Message Models ---


# class BaseMessageModel(BaseModel):
#     """Base model for common message validation."""

#     role: str
#     # Allow other fields, consistent with OpenAI schema often having extras
#     model_config = {"extra": "allow"}


# class SystemMessageModel(BaseMessageModel):
#     role: Literal["system"] = "system"
#     content: str = Field(..., min_length=1)  # System prompt shouldn't be empty


# class UserMessageModel(BaseMessageModel):
#     role: Literal["user"] = "user"
#     content: str = Field(..., min_length=1)  # User message shouldn't be empty


# class ToolCallModel(BaseModel):
#     """Represents a requested tool call by the assistant."""

#     id: str = Field(..., min_length=1)
#     type: Literal["function"] = "function"  # Currently only support 'function'
#     function: dict[str, str]  # Expecting {"name": "...", "arguments": "..."}

#     @field_validator("function")
#     @classmethod
#     def check_function_structure(cls, v):
#         if not isinstance(v, dict):
#             raise ValueError("function must be a dictionary")
#         if "name" not in v or "arguments" not in v:
#             raise ValueError(
#                 "function dictionary must contain 'name' and 'arguments' keys"
#             )
#         if not isinstance(v["name"], str) or not v["name"]:
#             raise ValueError("'name' must be a non-empty string")
#         if not isinstance(v["arguments"], str):  # Arguments string can be empty "{}"
#             raise ValueError("'arguments' must be a string")
#         return v


# class AssistantMessageModel(BaseMessageModel):
#     """Represents a message from the assistant, potentially with tool calls."""

#     role: Literal["assistant"] = "assistant"
#     content: str | None = None
#     tool_calls: list[ToolCallModel] | None = None

#     # Use model_validator for checks involving multiple fields
#     @model_validator(mode="after")
#     def check_content_or_tool_calls_present(self) -> "AssistantMessageModel":
#         if not self.content and not self.tool_calls:
#             raise ValueError("Assistant message must have 'content' or 'tool_calls'")
#         # Check for empty string content if tool_calls are also absent
#         if (
#             not self.tool_calls
#             and isinstance(self.content, str)
#             and not self.content.strip()
#         ):
#             raise ValueError(
#                 "Assistant message content cannot be empty or whitespace only if tool_calls are not present"
#             )
#         return self


# class ToolMessageModel(BaseMessageModel):
#     """Represents the result of a tool execution."""

#     role: Literal["tool"] = "tool"
#     tool_call_id: str = Field(..., min_length=1)
#     content: str  # Tool results are often JSON strings, but can be any string. Cannot be empty.

#     @field_validator("content")
#     @classmethod
#     def check_content_non_empty(cls, v):
#         if not isinstance(v, str) or not v.strip():
#             raise ValueError("Tool message content cannot be empty or whitespace only")
#         return v


# # --- Mapping from role to model ---
# # Useful for dynamic validation in append_message
# MESSAGE_MODEL_MAP: dict[str, type[BaseModel]] = {
#     "system": SystemMessageModel,
#     "user": UserMessageModel,
#     "assistant": AssistantMessageModel,
#     "tool": ToolMessageModel,
# }


# # --- Custom Exception ---
# class InvalidMessageError(ValueError):
#     """Custom exception for invalid message structures."""

#     pass


# class HistoryManager:
#     """
#     Manages the conversation history messages, ensuring structural validation.

#     Raises:
#         InvalidMessageError: If attempts are made to append messages
#                              that do not conform to the expected structure.
#     """

#     def __init__(
#         self, initial_messages: list[dict[str, Any]], system_prompt: str | None
#     ):
#         self.messages: list[dict[str, Any]] = (
#             []
#         )  # Initialize empty, append validated messages
#         self._system_prompt = system_prompt

#         # Add and validate system prompt first if provided
#         if self._system_prompt:
#             if (
#                 not isinstance(self._system_prompt, str)
#                 or not self._system_prompt.strip()
#             ):
#                 raise InvalidMessageError("System prompt must be a non-empty string.")
#             system_message = {"role": "system", "content": self._system_prompt}
#             # Validate system message structure upon initialization
#             try:
#                 SystemMessageModel.model_validate(system_message)
#                 self.messages.append(system_message)
#             except ValidationError as e:
#                 logger.error(f"Invalid system prompt structure: {e}", exc_info=True)
#                 raise InvalidMessageError(f"Invalid system prompt: {e}") from e

#         # Add and validate initial messages (excluding potential system prompt already added)
#         for msg in initial_messages:
#             # Avoid adding duplicate system prompt if it was in initial_messages
#             if msg.get("role") == "system" and self._system_prompt:
#                 continue
#             self.append_message(msg)  # Use append_message for validation

#         logger.debug(
#             f"HistoryManager initialized with {len(self.messages)} message(s)."
#         )

#     def _validate_and_append(self, message: dict[str, Any]):
#         """Internal helper to validate a message dict and append if valid."""
#         role = message.get("role")
#         model_cls = MESSAGE_MODEL_MAP.get(role)

#         if not model_cls:
#             raise InvalidMessageError(f"Unknown message role: '{role}'")

#         try:
#             # Validate the structure using the appropriate Pydantic model
#             # We validate the input dict, but store the dict itself for compatibility
#             # If we wanted to store model instances, we'd change self.messages type hint
#             validated_model = model_cls.model_validate(message)
#             # Append the original (or potentially cleaned by Pydantic) dictionary
#             self.messages.append(validated_model.model_dump(exclude_unset=True))
#             logger.debug(
#                 f"Appended validated message: Role: {role}, Keys: {list(message.keys())}"
#             )
#         except ValidationError as e:
#             logger.error(
#                 f"Invalid message format for role '{role}': {message}. Errors: {e}",
#                 exc_info=True,
#             )
#             # Propagate a specific error indicating the failure
#             raise InvalidMessageError(
#                 f"Invalid message format for role '{role}': {e}"
#             ) from e
#         except (
#             Exception
#         ) as e:  # Catch other unexpected errors during validation/dumping
#             logger.error(
#                 f"Unexpected error validating/appending message: {message}. Error: {e}",
#                 exc_info=True,
#             )
#             raise InvalidMessageError(
#                 f"Unexpected error processing message: {e}"
#             ) from e

#     def append_message(self, message: dict[str, Any]):
#         """Appends a raw message dictionary to the history after validation."""
#         if not isinstance(message, dict):
#             raise InvalidMessageError(
#                 f"Message must be a dictionary, got {type(message)}"
#             )
#         self._validate_and_append(message)

#     def append_user_message(self, content: str):
#         """Appends a user message after validation."""
#         message = {"role": "user", "content": content}
#         # Basic type check before Pydantic validation
#         if not isinstance(content, str):
#             raise InvalidMessageError("User message content must be a string.")
#         self._validate_and_append(message)

#     def append_assistant_message(
#         self, content: str | None, tool_calls: list[dict] | None
#     ):
#         """
#         Appends the assistant's message (content and/or tool calls) after validation.
#         Tool calls should be dictionaries matching the ToolCallModel structure.
#         """
#         message = {"role": "assistant", "content": content, "tool_calls": tool_calls}
#         # Pydantic will handle detailed validation via _validate_and_append
#         self._validate_and_append(message)

#     def append_tool_responses(self, results_for_history: dict[str, str]):
#         """
#         Appends multiple tool results/errors to the history after validation.

#         Args:
#             results_for_history: Dictionary mapping tool_call_id to the result/error string.
#         """
#         if not isinstance(results_for_history, dict):
#             raise InvalidMessageError("results_for_history must be a dictionary.")

#         logger.debug(
#             f"Attempting to append {len(results_for_history)} tool result(s) to message history."
#         )
#         for tool_id, result_content_str in results_for_history.items():
#             # Validation is handled by _validate_and_append using ToolMessageModel
#             message = {
#                 "role": "tool",
#                 "tool_call_id": tool_id,
#                 "content": result_content_str,
#             }
#             self._validate_and_append(message)
#             # Logging of error content within the result string can remain, as it's informational
#             self._log_tool_result_content(tool_id, result_content_str)

#     def _log_tool_result_content(self, tool_id: str, result_content_str: str):
#         """Helper to log informational details about tool result content."""
#         try:
#             # Attempt to parse JSON only for logging purposes
#             result_dict = json.loads(result_content_str)
#             if isinstance(result_dict, dict) and "error" in result_dict:
#                 logger.info(
#                     f"Appended tool call {tool_id} which reported an error: {result_dict.get('error_type', 'UNKNOWN')}",
#                     data={"error_message": result_dict.get("error")},
#                 )
#             else:
#                 logger.debug(f"Appended tool call {tool_id} result to history.")
#         except json.JSONDecodeError:
#             logger.debug(
#                 f"Appended tool call {tool_id} result (non-JSON or parse error) to history."
#             )  # Less alarming log level
#         except Exception as e:
#             logger.warning(
#                 f"Unexpected error during tool result logging (tool_id: {tool_id}): {e}"
#             )

#     def get_messages(self) -> list[dict[str, Any]]:
#         """Returns the current list of messages."""
#         # Return a copy to prevent external modification? Good practice.
#         return self.messages[:]

#     def get_openai_messages(self) -> list[dict[str, Any]]:
#         """Returns messages formatted for OpenAI API (strips unsupported fields)."""
#         # The utility function likely handles stripping fields already.
#         # If not, ensure only 'role', 'content', 'name', 'tool_calls', 'tool_call_id' are included.
#         return convert_to_openai_messages(self.messages)
