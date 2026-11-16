"""Serialization utilities for tool results and JSON handling."""

import json
import re
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def safe_json_loads(json_str: str | Any, context: str | None = None) -> Any:
    """
    Parse a JSON string after stripping surrounding whitespace and a whole-payload code fence.

    Args:
        json_str: The JSON string to parse (or any other type)
        context: Optional context string for logging (e.g., "planning_result", "tool_response")

    Returns:
        The parsed JSON value. A non-string input, or a string that is not valid JSON, is returned unchanged.
    """
    if not isinstance(json_str, str):
        return json_str

    try:
        return json.loads(cleanup_json_response(json_str))
    except json.JSONDecodeError as e:
        context_msg = f" (context: {context})" if context else ""
        logger.debug(f"JSON parsing failed{context_msg}: {e}. Returning the input unchanged.")
        return json_str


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
