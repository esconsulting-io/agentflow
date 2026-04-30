"""
Server-Sent Events (SSE) Utilities

Centralized SSE streaming implementation for consistent event streaming
across all AgentFlow endpoints. Combines safe serialization, proper headers,
and standard SSE features.
"""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from datetime import datetime, timezone
import inspect
import json
import os
import time
from typing import TYPE_CHECKING, Any

from fastapi.responses import StreamingResponse

from framework.logging.enhanced_logger import get_logger
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()

if TYPE_CHECKING:  # pragma: no cover
    from framework.models.executable import Event


def _is_internal_orchestration_event(event: "Event") -> bool:
    """Return True for internal orchestration marker events (delta with {final_response, tool_calls}).

    These are consumed by _process_chat_turn and must never reach clients.
    Used by both SSE streaming and non-streaming collection paths.
    """
    return (
        event.type.value == "delta"
        and isinstance(event.content, dict)
        and "final_response" in event.content
        and "tool_calls" in event.content
    )


def event_to_base_dict(event: "Event") -> dict[str, Any]:
    """
    Convert an Event to a JSON-ready dict (shared between SSE + non-stream collection).

    Intentionally excludes UI enrichment; use event_to_public_dict for the
    client-facing SSE/non-stream shape.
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
                "icon": event.metadata.icon,
                "display_name": event.metadata.display_name,
                "label": event.metadata.label,
                "description": event.metadata.description,
                "show_prompt_to_user": event.metadata.show_prompt_to_user,
                "show_in_timeline": event.metadata.show_in_timeline,
                "show_in_panel": event.metadata.show_in_panel,
                "source_type": event.metadata.source_type,
                # Include additional data (e.g., reflection metadata)
                **(event.metadata.additional_data if hasattr(event.metadata, "additional_data") else {}),
            }
            if event.metadata
            else None
        ),
    }


def _normalize_content_type(content_type: str | None, content: Any) -> str:
    """Normalize event content_type to the public API values clients expect."""
    if content_type and content_type.lower() in ["dict", "list"]:
        return "json"
    if content_type:
        return content_type.lower()
    if isinstance(content, (dict, list)):
        return "json"
    return "text"


def event_to_public_dict(event: "Event") -> dict[str, Any]:
    """Convert an Event to the enriched JSON shape used by both SSE and non-stream responses."""
    event_data = event_to_base_dict(event)
    if event.metadata:
        md = event_data.get("metadata") or {}
        custom = event.content.get("custom_metrics", {}) if isinstance(event.content, dict) else {}
        md.update(
            {
                "content_type": _normalize_content_type(
                    event.metadata.content_type,
                    event.content,
                ),
                "icon_color": event.metadata.icon_color,
                "animation_type": event.metadata.animation_type,
                "primary_total_tokens": custom.get("primary_total_tokens"),
                "primary_model": custom.get("primary_model"),
                "primary_context_window_size": custom.get("primary_context_window_size"),
                "primary_context_usage_percentage": custom.get("primary_context_usage_percentage"),
                "primary_reasoning_effort": custom.get("primary_reasoning_effort"),
            }
        )
        event_data["metadata"] = md
    return event_data


_JSON_SCALAR_TYPES = (str, int, float, bool)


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
    # Fast path for JSON-native scalars (str/int/float/bool/None). These are
    # the vast majority of values in a typical SSE event payload and must
    # bypass the cycle bookkeeping and introspection machinery below.
    if obj is None or isinstance(obj, _JSON_SCALAR_TYPES):
        return obj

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

# Shutdown flag: flipped by ``mark_sse_shutting_down`` at the top of the
# lifespan teardown so new SSE requests get an immediate 503 instead of
# acquiring a slot that would be yanked out from under them.
_shutting_down = False


def mark_sse_shutting_down() -> None:
    """Flip the SSE shutdown flag so ``try_acquire_sse_slot`` rejects new streams.

    Call at the top of the application shutdown path (before worker tasks
    are cancelled and before ``drain_background_tasks``) so in-flight
    streams get the full drain window while new requests fail fast.
    """
    global _shutting_down
    _shutting_down = True


# Reuse a single JSONEncoder for SSE frame serialization. ``json.dumps`` builds
# a fresh encoder on every call, which is wasted work on a per-event hot path —
# a long stream emits hundreds of frames. Payloads are pre-sanitized by
# ``safe_json_serialize`` / ``event_to_base_dict`` so the encoder only ever
# sees JSON-native types.
_SSE_JSON_ENCODER = json.JSONEncoder(
    ensure_ascii=False,
    separators=(",", ":"),
)


def _coerce_sse_id(value: Any) -> str | None:
    """Return a protocol-safe SSE id value, or None when no id is available."""
    if value is None:
        return None
    event_id = str(value).replace("\x00", "").replace("\r", "").replace("\n", "")
    return event_id or None


def _extract_sse_id(payload: Any) -> str | None:
    """Resolve the SSE frame id for dict/Event-derived payloads.

    ``event_id`` / ``sse_id`` are explicit protocol fields. ``seq`` is the
    common event cursor in AgentFlow streams, so it becomes the stable fallback
    for Event objects after ``event_to_base_dict`` and for plain dict payloads.
    """
    if not isinstance(payload, dict):
        return None
    for key in ("sse_id", "event_id"):
        event_id = _coerce_sse_id(payload.get(key))
        if event_id is not None:
            return event_id
    return _coerce_sse_id(payload.get("seq"))


def _encode_sse_frame(payload: Any) -> str:
    """Serialize a payload into an SSE frame with ``id:`` when available."""
    event_id = _extract_sse_id(payload)
    data = _SSE_JSON_ENCODER.encode(payload)
    if event_id is not None:
        return f"id: {event_id}\ndata: {data}\n\n"
    return f"data: {data}\n\n"


async def try_acquire_sse_slot() -> bool:
    """Non-blocking attempt to reserve an SSE connection slot.

    Returns True if a slot was acquired (caller MUST ensure the stream
    generator eventually releases it). Returns False when at capacity, or
    immediately if the process is shutting down so new requests get a 503
    instead of racing the drain window.
    """
    if _shutting_down:
        return False
    try:
        await asyncio.wait_for(_sse_semaphore.acquire(), timeout=0.01)
        return True
    except asyncio.TimeoutError:
        return False


def release_sse_slot() -> None:
    _sse_semaphore.release()


def create_sse_response(
    event_generator: AsyncIterator[Any],
    retry_timeout: int = 5000,
    connection_timeout: int = DEFAULT_SSE_CONNECTION_TIMEOUT,
    cancel_on_disconnect: bool = True,
) -> StreamingResponse:
    """
    Create a Server-Sent Events (SSE) response from an event generator.

    This function provides a centralized, production-ready SSE implementation with:
    - Proper SSE media type and headers
    - Safe JSON serialization
    - Consistent error handling
    - Retry configuration

    Args:
        event_generator: Async generator yielding Event objects or other data
        retry_timeout: Client retry timeout in milliseconds (default: 5000)
        connection_timeout: Max connection duration in seconds
        cancel_on_disconnect: When true, cancel the tracked root call if the
            client disconnects. Set false only for streams backed by detached
            background execution that should continue after navigation.

    Returns:
        StreamingResponse configured for SSE
    """

    async def sse_event_stream():
        """Convert events to proper SSE format."""
        # Lazy import to avoid circular import at module import time:
        # framework.models.executable -> framework.utils.serialization -> framework.utils.sse
        from framework.models.executable import Event
        from framework.observability.metrics import MetricsClient as _SSEMetrics

        _sse_metrics = _SSEMetrics.get()
        _sse_start = time.perf_counter()
        _sse_metrics.increment("sse.connections_opened")

        # Send SSE retry directive before any data events so the client
        # knows how long to wait before reconnecting on disconnect.
        yield f"retry: {retry_timeout}\n\n"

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

        async def _handle_stream_disconnect() -> None:
            """Best-effort cleanup when the client disconnects.

            Admin wildcard (no owner kwargs) is correct here: this handler is
            cancelling the very call_id it opened the stream with, so there's
            no cross-tenant risk. Re-reading ContextVars at disconnect time
            would be fragile — FastAPI may have torn them down by the time
            the async generator observes the cancel.
            """
            if cancel_on_disconnect and last_root_call_id:
                try:
                    from framework.cancellation import cancel_call

                    await cancel_call(last_root_call_id)
                    logger.info(f"Cancelled agent execution {last_root_call_id} on client disconnect")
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
                        f"SSE connection timed out after {connection_timeout}s (root_call_id={last_root_call_id})",
                    )
                    error_event = create_error_event(
                        TimeoutError(f"SSE connection timed out after {connection_timeout}s"),
                        call_id=last_root_call_id,
                    )
                    if last_root_call_id:
                        error_event["root_call_id"] = last_root_call_id
                    error_event.setdefault("seq", seq)
                    yield _encode_sse_frame(error_event)
                    await _handle_stream_disconnect()
                    return
                # Handle Event objects
                if isinstance(event, Event):
                    # Track the root call_id so error events can be attributed
                    if event.root_call_id:
                        last_root_call_id = event.root_call_id
                    elif not event.parent_call_id and not last_root_call_id:
                        last_root_call_id = event.call_id

                    # Filter internal orchestration marker events from outbound stream.
                    if _is_internal_orchestration_event(event):
                        continue

                    if event.seq is None:
                        raise ValueError(f"Event missing seq (call_id={event.call_id}, type={event.type.value})")

                    event_data = event_to_public_dict(event)

                    # Send as SSE data event
                    yield _encode_sse_frame(event_data)

                else:
                    # Handle non-Event objects with safe serialization
                    safe_event = safe_json_serialize(event)
                    if isinstance(safe_event, dict):
                        safe_event = dict(safe_event)
                        safe_event.setdefault("seq", seq)
                    seq += 1
                    yield _encode_sse_frame(safe_event)

        except asyncio.CancelledError:
            # Client disconnected — either cancel the backing call or only
            # detach from it, depending on how the stream was constructed.
            logger.debug(f"SSE stream cancelled (client disconnect, root_call_id={last_root_call_id})")
            _sse_metrics.increment("sse.disconnects", tags=["reason:cancelled"])
            # Release BEFORE re-raise: CancelledError propagation during task
            # teardown can prevent the finally block from executing. Swallow
            # any release failure so the primary CancelledError propagates —
            # a slot leak is recoverable; a masked cancel is not.
            try:
                _release_slot_once()
            except Exception as release_exc:  # noqa: BLE001
                logger.warning(f"SSE slot release failed during cancel: {release_exc}")
            await _handle_stream_disconnect()
            raise
        except GeneratorExit:
            logger.debug(f"SSE generator exit (client disconnect, root_call_id={last_root_call_id})")
            _sse_metrics.increment("sse.disconnects", tags=["reason:generator_exit"])
            # Release BEFORE re-raise: GeneratorExit during GC can skip finally.
            # Same swallow-on-release pattern: never mask GeneratorExit.
            try:
                _release_slot_once()
            except Exception as release_exc:  # noqa: BLE001
                logger.warning(f"SSE slot release failed during generator exit: {release_exc}")
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(_handle_stream_disconnect())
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
            yield _encode_sse_frame(error_event)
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
            "X-Accel-Buffering": "no",
        },
    )
