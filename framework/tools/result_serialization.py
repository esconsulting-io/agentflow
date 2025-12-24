"""
Tool result serialization helpers.

This module centralizes JSON-safe serialization for tool outputs so the same
logic is used across event streaming and REST responses (via safe_json_serialize),
and for tool messages persisted into conversation history (via JSON strings).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from framework.models.core_models import ToolResponse
from framework.utils.sse import safe_json_serialize

logger = logging.getLogger(__name__)


def tool_result_to_jsonable(result: Any) -> Any:
    """Convert a tool result to a JSON-serializable Python structure."""
    return safe_json_serialize(result)


def tool_result_to_json_string(result: Any, *, tool_name: str | None = None) -> str:
    """
    Serialize tool results/errors consistently into a JSON string suitable for
    conversation history.
    """
    try:
        content_to_serialize: Any | None = None
        error_info: dict[str, Any] | None = None

        if isinstance(result, ToolResponse):
            if result.error:
                error_info = {
                    "error": str(result.error.message),
                    "error_type": result.error.type or "TOOL_ERROR",
                }
            else:
                content_to_serialize = result.result
        elif isinstance(result, Exception):
            error_info = {"error": str(result), "error_type": type(result).__name__}
        elif isinstance(result, dict) and "error" in result:
            error_info = {
                "error": result.get("error", "Unknown error in dict"),
                "error_type": result.get("error_type", "TOOL_DICT_ERROR"),
            }
        else:
            content_to_serialize = result

        payload = error_info if error_info is not None else tool_result_to_jsonable(content_to_serialize)
        return json.dumps(payload)

    except Exception as e:
        logger.error(
            f"Tool result serialization failed for tool '{tool_name or 'unknown'}': {e}",
            exc_info=True,
        )
        return json.dumps(
            {"error": f"Serialization failed unexpectedly: {str(e)}", "error_type": "SERIALIZATION_ERROR"}
        )


