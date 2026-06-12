"""Serialization utilities for tool results and JSON handling."""

import json
import logging
import re
from typing import Any

from framework.tools.result_serialization import tool_result_to_json_string

logger = logging.getLogger(__name__)


# JSON serialization fallback removed - use safe_json_serialize from framework.utils.sse instead
# This eliminates duplication between json_serialize_fallback and safe_json_serialize


def safe_json_loads(json_str: str | Any, fallback: Any = None, context: str | None = None) -> Any:
    """
    Safely parse JSON string with automatic cleanup and error handling.

    Args:
        json_str: The JSON string to parse (or any other type)
        fallback: Value to return if parsing fails (defaults to the original value)
        context: Optional context string for logging (e.g., "planning_result", "tool_response")

    Returns:
        Parsed JSON object, or fallback value if parsing fails
    """
    # If it's not a string, return as-is
    if not isinstance(json_str, str):
        return json_str

    # Set fallback to original value if not provided
    if fallback is None:
        fallback = json_str

    try:
        # Clean up the JSON string first
        cleaned_json = cleanup_json_response(json_str)

        # Try to parse the cleaned JSON
        return json.loads(cleaned_json)

    except json.JSONDecodeError as e:
        # Log the parsing error with context
        context_msg = f" (context: {context})" if context else ""
        logger.debug(f"JSON parsing failed{context_msg}: {e}. Returning fallback value.")
        return fallback

    except (KeyError, TypeError) as e:
        # Handle any other unexpected errors
        context_msg = f" (context: {context})" if context else ""
        logger.warning(f"Unexpected error during JSON parsing{context_msg}: {e}. Returning fallback value.")
        return fallback


def serialize_tool_result(
    result: Any,
    tool_name: str | None = None,
    *,
    tool_call_id: str | None = None,
    include_retrieval_hint: bool = False,
) -> str:
    """
    Centralized function to serialize tool results/errors consistently into a JSON string
    suitable for adding to conversation history.

    Args:
        result: The result from a tool call (can be ToolResponse, Exception, dict, or other).
        tool_name: Optional name of the tool for logging.
        tool_call_id: Optional durable tool-call id for get_cached_result hints.
        include_retrieval_hint: Emit a get_cached_result hint only when the
            caller knows the tool_response row is already persisted.

    Returns:
        A JSON string representation of the result or error.
    """
    # Backward-compatible wrapper; tool serialization logic lives in framework.tools.*
    return tool_result_to_json_string(
        result,
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        include_retrieval_hint=include_retrieval_hint,
    )


def cleanup_json_response(json_str: str) -> str:
    """Clean up JSON response string by removing markdown code blocks and whitespace.

    Args:
        json_str: The JSON string to clean up

    Returns:
        Cleaned JSON string
    """
    # Remove any leading/trailing whitespace
    cleaned = json_str.strip()

    # Strip fenced code blocks with optional language tag (```json, ```JSON, ```).
    # This is intentionally conservative: it only strips if the whole payload looks fenced.
    fenced = re.fullmatch(r"```[a-zA-Z0-9_-]*\s*\n([\s\S]*?)\n```", cleaned)
    if fenced:
        cleaned = fenced.group(1).strip()

    return cleaned.strip()
