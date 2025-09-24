"""
Server-Sent Events (SSE) Utilities

Centralized SSE streaming implementation for consistent event streaming
across all AgentFlow endpoints. Combines safe serialization, proper headers,
and standard SSE features.
"""

import inspect
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi.responses import StreamingResponse

from ..logging.enhanced_logger import get_logger
from ..models.executable import Event
from ..utils.kwargs_utils import build_call_id

logger = get_logger()


def safe_json_serialize(obj: Any) -> Any:
    """
    Safely serialize objects to JSON, handling problematic types.

    Args:
        obj: Object to serialize

    Returns:
        JSON-serializable representation of the object
    """
    if obj is None:
        return None

    # Handle basic JSON-serializable containers first
    if isinstance(obj, dict):
        return {k: safe_json_serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [safe_json_serialize(item) for item in obj]

    # Prefer Pydantic BaseModel serialization when available to avoid deep, non-serializable internals
    try:
        # Pydantic v2
        if hasattr(obj, "model_dump") and callable(obj.model_dump):
            return obj.model_dump()
        # Pydantic v1
        if hasattr(obj, "dict") and callable(obj.dict):
            return obj.dict()
    except Exception:
        # Fall through to generic handling below
        pass

    # Handle async generators and other async objects
    if inspect.isasyncgen(obj):
        return f"<async_generator: {type(obj).__name__}>"
    elif inspect.iscoroutine(obj):
        return f"<coroutine: {type(obj).__name__}>"
    elif inspect.isgenerator(obj):
        return f"<generator: {type(obj).__name__}>"
    elif callable(obj):
        return f"<callable: {type(obj).__name__}>"

    # Handle complex objects
    if hasattr(obj, "__dict__"):
        try:
            # Try to convert to dict
            return {k: safe_json_serialize(v) for k, v in obj.__dict__.items()}
        except (TypeError, ValueError, AttributeError):
            return f"<object: {type(obj).__name__}>"

    # Handle iterables (but not strings)
    if hasattr(obj, "__iter__") and not isinstance(obj, (str, bytes)):
        try:
            return [safe_json_serialize(item) for item in obj]
        except (TypeError, ValueError, AttributeError):
            return f"<iterable: {type(obj).__name__}>"

    # Try standard JSON serialization
    try:
        json.dumps(obj)
        return obj
    except (TypeError, ValueError):
        return str(obj)


def create_error_event(error: Exception, call_id: str | None = None) -> dict[str, Any]:
    """
    Create a standardized error event.

    Args:
        error: The exception that occurred
        call_id: Optional call ID for tracing

    Returns:
        Standardized error event dictionary
    """
    return {
        "type": "error",
        "call_id": call_id or build_call_id("error"),
        "content": {"error_message": str(error), "error_type": type(error).__name__},
        "timestamp": time.time(),
    }


def create_sse_response(
    event_generator: AsyncIterator[Any],
    enable_heartbeat: bool = False,
    heartbeat_interval: int = 30,
    retry_timeout: int = 5000,
) -> StreamingResponse:
    """
    Create a Server-Sent Events (SSE) response from an event generator.

    This function provides a centralized, production-ready SSE implementation with:
    - Proper SSE media type and headers
    - Safe JSON serialization
    - Consistent error handling
    - Optional heartbeat support
    - Retry configuration

    Args:
        event_generator: Async generator yielding Event objects or other data
        enable_heartbeat: Whether to send periodic heartbeat events
        heartbeat_interval: Seconds between heartbeat events (default: 30)
        retry_timeout: Client retry timeout in milliseconds (default: 5000)

    Returns:
        StreamingResponse configured for SSE
    """

    def _normalize_content_type(content_type: str, content: Any) -> str:
        """Normalize content_type to standard values."""
        if content_type and content_type.lower() in ["dict", "list"]:
            return "json"
        if content_type:
            return content_type.lower()
        # Fallback detection
        if isinstance(content, (dict, list)):
            return "json"
        return "text"

    async def sse_event_stream():
        """Convert events to proper SSE format."""
        last_heartbeat = time.time()

        try:
            async for event in event_generator:
                # Handle Event objects
                if isinstance(event, Event):
                    event_data = {
                        "type": event.type.value,
                        "call_id": event.call_id,
                        "parent_call_id": event.parent_call_id,
                        "root_call_id": event.root_call_id,
                        "content": safe_json_serialize(event.content),
                        "timestamp": event.timestamp.isoformat(),
                        "metadata": (
                            {
                                "icon": event.metadata.icon if event.metadata else None,
                                "display_name": (
                                    event.metadata.display_name
                                    if event.metadata
                                    else None
                                ),
                                "description": (
                                    event.metadata.description
                                    if event.metadata
                                    else None
                                ),
                                "content_type": _normalize_content_type(
                                    (
                                        event.metadata.content_type
                                        if event.metadata
                                        else None
                                    ),
                                    event.content,
                                ),
                                "icon_color": (
                                    event.metadata.icon_color
                                    if event.metadata
                                    else None
                                ),
                                "animation_type": (
                                    event.metadata.animation_type
                                    if event.metadata
                                    else None
                                ),
                                # Context window usage information (extracted from content for END events)
                                "context_window_size": (
                                    event.content.get("context_window_size")
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                                "context_usage_percentage": (
                                    event.content.get("context_usage_percentage")
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                                # Primary per-request metrics for UI
                                "primary_total_tokens": (
                                    event.content.get("custom_metrics", {}).get(
                                        "primary_total_tokens"
                                    )
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                                # Include additional data (e.g., reflection metadata)
                                **(
                                    event.metadata.additional_data
                                    if event.metadata
                                    and hasattr(event.metadata, "additional_data")
                                    else {}
                                ),
                                "primary_model": (
                                    event.content.get("custom_metrics", {}).get(
                                        "primary_model"
                                    )
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                                "primary_context_window_size": (
                                    event.content.get("custom_metrics", {}).get(
                                        "primary_context_window_size"
                                    )
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                                "primary_context_usage_percentage": (
                                    event.content.get("custom_metrics", {}).get(
                                        "primary_context_usage_percentage"
                                    )
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                            }
                            if event.metadata
                            else None
                        ),
                    }

                    # Send as SSE data event
                    yield f"data: {json.dumps(event_data)}\n\n"

                else:
                    # Handle non-Event objects with safe serialization
                    safe_event = safe_json_serialize(event)
                    yield f"data: {json.dumps(safe_event)}\n\n"

                # Send heartbeat if enabled and interval passed
                if enable_heartbeat:
                    current_time = time.time()
                    if current_time - last_heartbeat >= heartbeat_interval:
                        yield f": heartbeat at {current_time}\n\n"
                        last_heartbeat = current_time

        except Exception as e:
            logger.error(f"Error in SSE event stream: {e}", exc_info=True)

            # Send standardized error event
            error_event = create_error_event(e)
            yield f"data: {json.dumps(error_event)}\n\n"

    # Return StreamingResponse with proper SSE configuration
    return StreamingResponse(
        sse_event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Cache-Control",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
            "Retry": str(retry_timeout),  # Client retry configuration
        },
    )
