# import logging
# import time
# from typing import Any
# from uuid import uuid4

# from openai.types.chat.chat_completion_chunk import (
#     ChatCompletionChunk,
#     Choice,
#     ChoiceDelta,
# )
# from pydantic import BaseModel, Field, ValidationError, create_model

# logger = logging.getLogger(__name__)

# # Cache for Pydantic models created from tool schemas
# tool_models_cache = {}


# def convert_to_openai_messages(messages: list[dict]) -> list[dict]:
#     """Convert rich history format to OpenAI format."""
#     openai_messages = []
#     for msg in messages:
#         if msg.get("role") in ["user", "assistant", "tool"]:
#             openai_msg = {"role": msg["role"], "content": msg["content"]}

#             if msg.get("tool_calls"):
#                 openai_msg["tool_calls"] = msg["tool_calls"]

#             if msg.get("tool_call_id"):
#                 openai_msg["tool_call_id"] = msg["tool_call_id"]

#             openai_messages.append(openai_msg)
#     return openai_messages


# def convert_mcp_tools_to_openai_format(mcp_tools: list[dict]) -> list[dict]:
#     """Convert MCP tools to OpenAI format, skipping malformed entries."""
#     # TODO: This function needs to be updated or replaced.
#     # It should take the output of the new BaseAgent.list_tools() and convert it
#     # to the OpenAI tool format if necessary. The new format might be different.
#     logger.warning(
#         "convert_mcp_tools_to_openai_format is deprecated and needs refactoring. Returning empty list."
#     )
#     return []
#     # openai_tools = []
#     # if not isinstance(mcp_tools, list):
#     #     logger.error(f"Expected a list of tools, but got {type(mcp_tools)}. Returning empty list.")
#     #     return []

#     # for tool in mcp_tools:
#     #     if not isinstance(tool, dict):
#     #         logger.warning(f"Skipping invalid tool entry (not a dict): {tool}")
#     #         continue

#     #     name = tool.get("name")
#     #     description = tool.get("description")
#     #     input_schema = tool.get("inputSchema")

#     #     if not all([name, description, input_schema]):
#     #         logger.warning(f"Skipping tool due to missing fields (name, description, or inputSchema): {tool.get('name', '[NAME MISSING]')}")
#     #         continue

#     #     openai_tools.append({
#     #         "type": "function",
#     #         "function": {
#     #             "name": name,
#     #             "description": description,
#     #             "parameters": input_schema
#     #         }
#     #     })
#     # return openai_tools


# def extract_tool_result(result: Any) -> str:
#     """Extract text content from tool result."""
#     if isinstance(result, list) and len(result) > 0 and hasattr(result[0], "text"):
#         return result[0].text
#     return str(result)


# def create_error_chunk(
#     error_message: str,
#     model: str = "gpt-4o",
#     tool_name: str = None,
#     tool_call_id: str = None,
# ) -> ChatCompletionChunk | dict[str, Any]:
#     """Create a standardized error response for streaming.

#     Returns either a ChatCompletionChunk (OpenAI format) or a Dict (custom format)
#     based on whether tool-specific info is provided.
#     """
#     if tool_name or tool_call_id:
#         # Custom format for tool-specific errors
#         return {
#             "type": "error",
#             "content": error_message,
#             "tool": tool_name,
#             "tool_call_id": tool_call_id,
#         }

#     # OpenAI format for general errors
#     return ChatCompletionChunk(
#         id=str(uuid4()),
#         object="chat.completion.chunk",
#         created=int(time.time()),
#         model=model,
#         choices=[
#             Choice(
#                 index=0,
#                 delta=ChoiceDelta(content=f"Error: {error_message}"),
#             )
#         ],
#     )


# def create_pydantic_model_from_schema(
#     tool_name: str, schema: dict[str, Any]
# ) -> type[BaseModel]:
#     """Create a Pydantic model from a JSON schema, using a cache."""
#     if tool_name in tool_models_cache:
#         return tool_models_cache[tool_name]

#     properties = schema.get("properties", {})
#     required = schema.get("required", [])

#     fields = {}
#     for prop_name, prop_schema in properties.items():
#         field_type = Any
#         if prop_schema.get("type") == "string":
#             field_type = str
#         elif prop_schema.get("type") == "number":
#             field_type = float
#         elif prop_schema.get("type") == "integer":
#             field_type = int
#         elif prop_schema.get("type") == "boolean":
#             field_type = bool
#         elif prop_schema.get("type") == "array":
#             field_type = list[Any]

#         fields[prop_name] = (
#             field_type,
#             Field(
#                 default=(
#                     ... if prop_name in required else None
#                 ),  # Pydantic v2 style required fields
#                 description=prop_schema.get("description", ""),
#                 title=prop_schema.get("title", prop_name),
#             ),
#         )

#     model = create_model(f"{tool_name.capitalize()}ArgsModel", **fields)
#     tool_models_cache[tool_name] = model
#     return model


# def validate_tool_arguments(
#     tool_name: str, tool_args: dict[str, Any], schema: dict[str, Any]
# ) -> dict[str, Any]:
#     """Validate tool arguments against the schema using a dynamically created Pydantic model."""
#     try:
#         model_class = create_pydantic_model_from_schema(tool_name, schema)
#         model = model_class(**tool_args)
#         return model.dict(exclude_none=True)
#     except ValidationError as e:
#         error_messages = [
#             f"{err.get('loc', ['unknown'])[0]}: {err.get('msg', 'Unknown error')}"
#             for err in e.errors()
#         ]
#         error_text = ", ".join(error_messages)
#         logger.error(f"Validation error for tool {tool_name}: {error_text}")
#         raise ValueError(f"Invalid arguments for tool {tool_name}: {error_text}")
