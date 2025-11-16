from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)


def convert_to_openai_messages(messages: list[dict]) -> list[dict]:
    """Convert rich history format to OpenAI format."""
    openai_messages = []
    for msg in messages:
        # Handle both dict and Pydantic model cases
        if hasattr(msg, "get"):  # Dictionary-like
            role = msg.get("role")
            content = msg.get("content")
            tool_calls = msg.get("tool_calls")
            tool_call_id = msg.get("tool_call_id")
            name = msg.get("name")
        else:  # Assume Pydantic model with attributes
            role = getattr(msg, "role", None)
            content = getattr(msg, "content", None)
            tool_calls = getattr(msg, "tool_calls", None)
            tool_call_id = getattr(msg, "tool_call_id", None)
            name = getattr(msg, "name", None)

        # Filter roles for OpenAI compatibility
        if role in ["user", "assistant", "tool", "system"]:
            openai_msg = {
                "role": role,
                "content": content or "",  # Ensure content is never None
            }

            # Include necessary fields if present
            if tool_calls:
                openai_msg["tool_calls"] = tool_calls
            if tool_call_id:
                openai_msg["tool_call_id"] = tool_call_id
            if name:  # For tool role
                openai_msg["name"] = name

            # Filter out messages with None content unless it's a tool call message
            if (
                openai_msg["content"] is not None
                or openai_msg.get("tool_calls") is not None
                or openai_msg["role"] == "tool"
            ):
                openai_messages.append(openai_msg)

    return openai_messages


def parse_tool_calls(tool_calls: list[dict] | None) -> dict[str, dict[str, str]]:
    """
    Parse tool calls from LLM response into a format suitable for concurrent execution.

    Args:
        tool_calls: List of tool call dictionaries from LLM response, or None

    Returns:
        Dictionary mapping tool_call_id to tool call details:
        {
            "call_123": {
                "name": "search",
                "arguments": '{"query": "example"}'
            },
            ...
        }
    """
    if not tool_calls:
        return {}

    result = {}
    for tool_call in tool_calls:
        tool_call_id = tool_call.get("id")
        if not tool_call_id:
            continue

        function = tool_call.get("function", {})
        result[tool_call_id] = {
            "name": function.get("name", ""),
            "arguments": function.get("arguments", "{}"),
        }

    return result


def extract_tool_result(result: Any) -> str:
    """
    Extract text content from tool result with better structured data handling.

    Args:
        result: The result to convert to a string

    Returns:
        String representation of the result
    """
    # Handle simple scalar types directly
    if isinstance(result, str | int | float | bool | type(None)):
        return str(result)

    # Handle structured data (dicts and lists)
    if isinstance(result, dict | list):
        try:
            # Use json.dumps with indentation for readability
            return json.dumps(result, indent=2, default=str, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"Failed to serialize result to JSON: {e}")
            # Fall back to string representation
            return str(result)

    # Handle other objects (like Pydantic models)
    if hasattr(result, "model_dump"):
        try:
            # Try using Pydantic's model_dump if available
            return json.dumps(result.model_dump(), indent=2, default=str, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"Failed to serialize Pydantic model: {e}")

    # Final fallback for any other type
    return str(result)
