"""Serialization utilities for tool results and JSON handling."""

import json
import logging
from datetime import datetime
from typing import Any

from framework.models.core_models import ToolResponse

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

    except Exception as e:
        # Handle any other unexpected errors
        context_msg = f" (context: {context})" if context else ""
        logger.warning(f"Unexpected error during JSON parsing{context_msg}: {e}. Returning fallback value.")
        return fallback


def serialize_tool_result(result: Any, tool_name: str | None = None) -> str:
    """
    Centralized function to serialize tool results/errors consistently into a JSON string
    suitable for adding to conversation history.

    Args:
        result: The result from a tool call (can be ToolResponse, Exception, dict, or other).
        tool_name: Optional name of the tool for logging.

    Returns:
        A JSON string representation of the result or error.
    """
    try:
        content_to_serialize = None
        error_info = None

        if isinstance(result, ToolResponse):
            if result.error:
                error_info = {
                    "error": str(result.error.message),  # Access message from ErrorInfo
                    "error_type": result.error.type or "TOOL_ERROR",  # Access type from ErrorInfo
                }
            else:
                # Serialize the actual result content from the ToolResponse
                content_to_serialize = result.result
        elif isinstance(result, Exception):
            error_info = {"error": str(result), "error_type": type(result).__name__}
        elif isinstance(result, dict) and "error" in result:
            # Handle dicts that explicitly represent an error
            error_info = {
                "error": result.get("error", "Unknown error in dict"),
                "error_type": result.get("error_type", "TOOL_DICT_ERROR"),
            }
        else:
            # Assume it's a normal result to be serialized
            content_to_serialize = result

        if error_info:
            # Serialize the error dictionary
            try:
                return json.dumps(error_info)
            except TypeError:
                # Handle cases where error info itself isn't directly serializable
                return json.dumps(
                    {
                        "error": str(error_info.get("error", "Unserializable error object")),
                        "error_type": error_info.get("error_type", "SERIALIZATION_ERROR_IN_ERROR"),
                    }
                )
        else:
            # Serialize the successful result content
            try:
                # Use safe_json_serialize for complex types
                from framework.utils.sse import safe_json_serialize
                serialized = safe_json_serialize(content_to_serialize)
                return json.dumps(serialized)
            except TypeError as te:
                # Fallback if default serializer still fails
                logger.warning(
                    f"JSON serialization failed for tool '{tool_name or 'unknown'}': {te}. Falling back to string representation."
                )
                return json.dumps(str(content_to_serialize))  # Serialize the string representation

    except Exception as e:
        # Catch-all for unexpected serialization errors
        error_msg = f"Serialization failed unexpectedly: {str(e)}"
        logger.error(
            f"Serialization error for tool '{tool_name or 'unknown'}': {e}",
            exc_info=True,
        )
        # Return a JSON error message
        return json.dumps({"error": error_msg, "error_type": "SERIALIZATION_ERROR"})


def cleanup_json_response(json_str: str) -> str:
    """Clean up JSON response string by removing markdown code blocks and whitespace.

    Args:
        json_str: The JSON string to clean up

    Returns:
        Cleaned JSON string
    """
    # Remove any leading/trailing whitespace
    cleaned = json_str.strip()

    # Remove any markdown code block markers
    if cleaned.startswith("```json"):
        cleaned = cleaned[7:]
    if cleaned.startswith("```"):
        cleaned = cleaned[3:]
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3]

    return cleaned.strip()
