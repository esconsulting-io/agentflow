"""
Server-Sent Events (SSE) Utilities

Centralized SSE streaming implementation for consistent event streaming
across all AgentFlow endpoints. Combines safe serialization, proper headers,
and standard SSE features.
"""

import asyncio
import contextlib
import inspect
import json
import os
import time
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from fastapi.responses import StreamingResponse

from framework.logging.enhanced_logger import get_logger
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()

if TYPE_CHECKING:  # pragma: no cover
    from framework.models.executable import Event


def event_to_base_dict(event: "Event") -> dict[str, Any]:
    """
    Convert an Event to a JSON-ready dict (shared between SSE + non-stream collection).

    Intentionally excludes SSE-specific metadata enrichment (content_type normalization,
    icon_color, derived metrics) so callers can extend as needed without changing
    the base event contract.
    """
    return {
        "type": event.type.value,
        "call_id": event.call_id,
        "parent_call_id": event.parent_call_id,
        "root_call_id": event.root_call_id,
        "content": safe_json_serialize(event.content),
        "timestamp": event.timestamp.isoformat(),
        "seq": event.seq,  # Sequence number for deterministic ordering
        "metadata": (
            {
                "icon": (event.metadata.icon if event.metadata else None),
                "display_name": (event.metadata.display_name if event.metadata else None),
                "label": (event.metadata.label if event.metadata else None),
                "description": (event.metadata.description if event.metadata else None),
                "show_prompt_to_user": (event.metadata.show_prompt_to_user if event.metadata else False),
                "show_in_timeline": (event.metadata.show_in_timeline if event.metadata else True),
                "show_in_panel": (event.metadata.show_in_panel if event.metadata else False),
                "source_type": (event.metadata.source_type if event.metadata else None),
                # Include additional data (e.g., reflection metadata)
                **(
                    event.metadata.additional_data
                    if event.metadata and hasattr(event.metadata, "additional_data")
                    else {}
                ),
            }
            if event.metadata
            else None
        ),
    }


def safe_json_serialize(
    obj: Any,
    *,
    _seen: set[int] | None = None,
    _depth: int = 0,
    _max_depth: int = 6,
) -> Any:
    """
    Safely serialize objects to JSON, handling problematic types.

    Args:
        obj: Object to serialize

    Returns:
        JSON-serializable representation of the object
    """
    if obj is None:
        return None

    if _seen is None:
        _seen = set()

    # Depth/cycle guard for complex objects
    if _depth > _max_depth:
        return f"<{type(obj).__name__}>"
    obj_id = id(obj)
    if obj_id in _seen:
        return f"<cycle:{type(obj).__name__}>"
    _seen.add(obj_id)
    try:
        # Handle basic JSON-serializable containers first
        if isinstance(obj, dict):
            return {
                k: safe_json_serialize(v, _seen=_seen, _depth=_depth + 1, _max_depth=_max_depth) for k, v in obj.items()
            }
        if isinstance(obj, (list, tuple, set)):
            return [safe_json_serialize(item, _seen=_seen, _depth=_depth + 1, _max_depth=_max_depth) for item in obj]

        # Prefer Pydantic BaseModel serialization when available to avoid deep, non-serializable internals
        try:
            # Pydantic v2
            if hasattr(obj, "model_dump") and callable(obj.model_dump):
                return obj.model_dump()
            # Pydantic v1
            if hasattr(obj, "dict") and callable(obj.dict):
                return obj.dict()
        except (json.JSONDecodeError, KeyError, TypeError):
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
                return {
                    k: safe_json_serialize(v, _seen=_seen, _depth=_depth + 1, _max_depth=_max_depth)
                    for k, v in obj.__dict__.items()
                }
            except (TypeError, ValueError, AttributeError):
                return f"<object: {type(obj).__name__}>"

        # Avoid exhausting arbitrary iterables (could be infinite, stateful, or expensive).
        if hasattr(obj, "__iter__") and not isinstance(obj, (str, bytes, dict, list, tuple, set)):
            return f"<iterable: {type(obj).__name__}>"

        # Try standard JSON serialization
        try:
            json.dumps(obj)
            return obj
        except (TypeError, ValueError):
            return str(obj)
    finally:
        # Treat _seen as a recursion stack, not a global visited set, so shared references
        # across siblings don't get misclassified as cycles.
        _seen.discard(obj_id)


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
        # Keep ISO8601 as primary to match Event.timestamp; also include unix for debugging.
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "timestamp_unix": time.time(),
    }


DEFAULT_SSE_CONNECTION_TIMEOUT = 1800  # 30 minutes max for any SSE connection

# Cap concurrent SSE streams per replica. When full, create_sse_response returns
# 503 so the load balancer routes to another replica.
_MAX_SSE_CONNECTIONS = int(os.getenv("MAX_SSE_CONNECTIONS", "200"))
_sse_semaphore = asyncio.Semaphore(_MAX_SSE_CONNECTIONS)


async def try_acquire_sse_slot() -> bool:
    """Non-blocking attempt to reserve an SSE connection slot.

    Returns True if a slot was acquired (caller MUST ensure the stream
    generator eventually releases it). Returns False when at capacity.
    """
    # Don't use asyncio.wait_for(acquire(), timeout=0.0) — on Python 3.14+
    # the zero-timeout fast path cancels the task before the coroutine runs,
    # so it ALWAYS times out even when slots are available.
    if _sse_semaphore.locked():
        return False
    # Value > 0 guarantees acquire() completes without suspension.
    await _sse_semaphore.acquire()
    return True


def release_sse_slot() -> None:
    _sse_semaphore.release()


def create_sse_response(
    event_generator: AsyncIterator[Any],
    enable_heartbeat: bool = False,
    heartbeat_interval: int = 30,
    retry_timeout: int = 5000,
    connection_timeout: int = DEFAULT_SSE_CONNECTION_TIMEOUT,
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
        # Lazy import to avoid circular import at module import time:
        # framework.models.executable -> framework.utils.serialization -> framework.utils.sse
        from framework.models.executable import Event
        from framework.observability.metrics import MetricsClient as _SSEMetrics

        _sse_metrics = _SSEMetrics.get()
        _sse_start = time.perf_counter()
        _sse_metrics.increment("sse.connections_opened")

        last_heartbeat = time.time()
        connection_start = time.monotonic()
        seq = 0  # fallback sequencing for non-Event payloads only
        last_root_call_id: str | None = None  # track for error event attribution

        # Guard against slot leaks: CancelledError/GeneratorExit re-raises can
        # prevent the finally block from executing in async generators.  Release
        # exactly once regardless of which exit path fires.
        _slot_released = False

        def _release_slot_once() -> None:
            nonlocal _slot_released
            if not _slot_released:
                _slot_released = True
                release_sse_slot()

        async def _cancel_agent_on_disconnect() -> None:
            """Best-effort cancellation of the agent execution when the client disconnects."""
            if last_root_call_id:
                try:
                    from framework.cancellation import cancel_call

                    await cancel_call(last_root_call_id)
                    logger.info("Cancelled agent execution %s on client disconnect", last_root_call_id)
                except (ValueError, TypeError, RuntimeError):
                    pass
            if hasattr(event_generator, "aclose"):
                with contextlib.suppress(Exception):
                    await event_generator.aclose()

        try:
            async for event in event_generator:
                # Check connection timeout
                if time.monotonic() - connection_start > connection_timeout:
                    logger.warning(
                        "SSE connection timed out after %ds (root_call_id=%s)",
                        connection_timeout,
                        last_root_call_id,
                    )
                    error_event = create_error_event(
                        TimeoutError(f"SSE connection timed out after {connection_timeout}s"),
                        call_id=last_root_call_id,
                    )
                    if last_root_call_id:
                        error_event["root_call_id"] = last_root_call_id
                    error_event.setdefault("seq", seq)
                    yield f"data: {json.dumps(error_event)}\n\n"
                    await _cancel_agent_on_disconnect()
                    return
                # Handle Event objects
                if isinstance(event, Event):
                    # Track the root call_id so error events can be attributed
                    if event.root_call_id:
                        last_root_call_id = event.root_call_id
                    elif not event.parent_call_id and not last_root_call_id:
                        last_root_call_id = event.call_id

                    # Filter internal orchestration marker events from outbound stream:
                    # delta with {final_response, tool_calls}
                    if (
                        event.type.value == "delta"
                        and isinstance(event.content, dict)
                        and "final_response" in event.content
                        and "tool_calls" in event.content
                    ):
                        continue

                    if event.seq is None:
                        raise ValueError(f"Event missing seq (call_id={event.call_id}, type={event.type.value})")

                    event_data = event_to_base_dict(event)
                    if event.metadata:
                        md = event_data.get("metadata") or {}
                        md.update(
                            {
                                "content_type": _normalize_content_type(
                                    (event.metadata.content_type if event.metadata else None),
                                    event.content,
                                ),
                                "icon": (event.metadata.icon if event.metadata else None),
                                "icon_color": (event.metadata.icon_color if event.metadata else None),
                                "animation_type": (event.metadata.animation_type if event.metadata else None),
                                "display_name": (event.metadata.display_name if event.metadata else None),
                                "label": (event.metadata.label if event.metadata else None),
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
                                    event.content.get("custom_metrics", {}).get("primary_total_tokens")
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                                "primary_model": (
                                    event.content.get("custom_metrics", {}).get("primary_model")
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                                "primary_context_window_size": (
                                    event.content.get("custom_metrics", {}).get("primary_context_window_size")
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                                "primary_context_usage_percentage": (
                                    event.content.get("custom_metrics", {}).get("primary_context_usage_percentage")
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                                "primary_reasoning_effort": (
                                    event.content.get("custom_metrics", {}).get("primary_reasoning_effort")
                                    if isinstance(event.content, dict)
                                    else None
                                ),
                            }
                        )
                        event_data["metadata"] = md

                    # Send as SSE data event
                    yield f"data: {json.dumps(event_data)}\n\n"

                else:
                    # Handle non-Event objects with safe serialization
                    safe_event = safe_json_serialize(event)
                    if isinstance(safe_event, dict):
                        safe_event = dict(safe_event)
                        safe_event.setdefault("seq", seq)
                    seq += 1
                    yield f"data: {json.dumps(safe_event)}\n\n"

                # Send heartbeat if enabled and interval passed
                if enable_heartbeat:
                    current_time = time.time()
                    if current_time - last_heartbeat >= heartbeat_interval:
                        yield f": heartbeat at {current_time}\n\n"
                        last_heartbeat = current_time

        except asyncio.CancelledError:
            # Client disconnected — cancel the agent so it stops consuming LLM tokens
            logger.debug("SSE stream cancelled (client disconnect, root_call_id=%s)", last_root_call_id)
            _sse_metrics.increment("sse.disconnects", tags=["reason:cancelled"])
            # Release BEFORE re-raise: CancelledError propagation during task
            # teardown can prevent the finally block from executing.
            _release_slot_once()
            await _cancel_agent_on_disconnect()
            raise
        except GeneratorExit:
            logger.debug("SSE generator exit (client disconnect, root_call_id=%s)", last_root_call_id)
            _sse_metrics.increment("sse.disconnects", tags=["reason:generator_exit"])
            # Release BEFORE re-raise: GeneratorExit during GC can skip finally.
            _release_slot_once()
            if last_root_call_id:
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(_cancel_agent_on_disconnect())
            raise
        except Exception as e:
            logger.error(f"Error in SSE event stream: {e}", exc_info=True)
            _sse_metrics.increment("sse.disconnects", tags=["reason:error"])

            # Send standardized error event using the tracked root call_id so the
            # frontend can match it to the active operation and clear loading state.
            error_event = create_error_event(e, call_id=last_root_call_id)
            if last_root_call_id:
                error_event["root_call_id"] = last_root_call_id
            error_event.setdefault("seq", seq)
            yield f"data: {json.dumps(error_event)}\n\n"
        finally:
            _release_slot_once()
            _sse_duration = time.perf_counter() - _sse_start
            _sse_metrics.histogram("sse.duration_seconds", _sse_duration)
            _sse_metrics.increment("sse.connections_closed")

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
