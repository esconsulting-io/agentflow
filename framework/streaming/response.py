"""SSE response construction: frame encoding, heartbeat and timeout handling, and lease-owned streaming responses."""

import asyncio
from collections.abc import AsyncIterator
import contextlib
import json
import time
from typing import Any

from fastapi.responses import StreamingResponse

from config import settings
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event
from framework.services.artifact_draft_projection import LiveDraftWithholder
from framework.streaming.capacity import SseSlotLease, _get_running_loop_or_none
from framework.streaming.event_json import create_error_event, event_to_public_dict, is_trace_phase_event
from framework.utils.serialization import safe_json_serialize

logger = get_logger()


DEFAULT_SSE_CONNECTION_TIMEOUT = 1800  # 30 minutes max for any SSE connection
DEFAULT_SSE_HEARTBEAT_INTERVAL = settings.SSE_HEARTBEAT_INTERVAL_SECONDS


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


class _LeaseOwnedStreamingResponse(StreamingResponse):
    """StreamingResponse that releases capacity even when ASGI setup fails."""

    def __init__(self, *args: Any, sse_lease: SseSlotLease | None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._sse_lease = sse_lease

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._sse_lease is not None:
                self._sse_lease.release()


def create_sse_response(
    event_generator: AsyncIterator[Any],
    retry_timeout: int = 5000,
    connection_timeout: int = DEFAULT_SSE_CONNECTION_TIMEOUT,
    cancel_on_disconnect: bool = True,
    heartbeat_interval: float = DEFAULT_SSE_HEARTBEAT_INTERVAL,
    sse_lease: SseSlotLease | None = None,
    include_trace_phases: bool = False,
) -> StreamingResponse:
    """
    Create a Server-Sent Events (SSE) response from an event generator.

    Events become ``data:`` frames (with ``id:`` when the payload carries one),
    stream failures and the connection timeout become a terminal error frame,
    and the capacity lease is released when the stream ends.

    Args:
        event_generator: Async generator yielding Event objects or other data
        retry_timeout: Reconnect delay in milliseconds sent to the client as the
            first ``retry:`` directive.
        connection_timeout: Maximum stream duration in seconds; when reached the
            stream emits a ``TimeoutError`` error frame and closes.
        heartbeat_interval: Seconds of producer silence after which a
            ``: heartbeat`` comment frame is sent to keep the connection open.
        cancel_on_disconnect: When true, cancel the tracked root call if the
            client disconnects. Set false only for streams backed by detached
            background execution that should continue after navigation.
        sse_lease: Exact capacity lease owned by this response. Omit only when
            the caller did not acquire managed SSE capacity.
        include_trace_phases: When true, include internal trace-phase diagnostic
            events in the public SSE stream.

    Returns:
        StreamingResponse configured for SSE
    """

    async def sse_event_stream():
        """Convert events to proper SSE format."""
        _sse_metrics: Any | None = None
        _sse_start = time.perf_counter()

        connection_start = time.monotonic()
        seq = 0  # fallback sequencing for non-Event payloads only
        last_emitted_seq: int | None = None
        last_root_call_id: str | None = None  # track for error event attribution
        pump_task: asyncio.Task[None] | None = None

        def _record_sse_metric(method_name: str, *args: Any, **kwargs: Any) -> None:
            if _sse_metrics is None:
                return
            with contextlib.suppress(Exception):
                getattr(_sse_metrics, method_name)(*args, **kwargs)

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
                except (ValueError, TypeError, RuntimeError) as exc:
                    logger.warning(
                        f"SSE disconnect could not cancel root call: {exc}",
                        event="sse.disconnect_cancel_failed",
                        data={"root_call_id": last_root_call_id},
                    )
            if hasattr(event_generator, "aclose"):
                with contextlib.suppress(Exception):
                    await event_generator.aclose()

        def _record_emitted_seq(value: Any) -> None:
            nonlocal last_emitted_seq
            if isinstance(value, int) and not isinstance(value, bool):
                last_emitted_seq = value if last_emitted_seq is None else max(last_emitted_seq, value)

        def _next_terminal_seq() -> int:
            return (last_emitted_seq + 1) if last_emitted_seq is not None else seq

        try:
            try:
                from framework.observability.metrics import MetricsClient as _SSEMetrics

                _sse_metrics = _SSEMetrics.get()
                _record_sse_metric("increment", "sse.connections_opened")
            except Exception as metrics_exc:  # noqa: BLE001 — metrics must never affect stream cleanup
                logger.debug(f"SSE metrics unavailable: {metrics_exc}")

            # Send SSE retry directive before any data events so the client
            # knows how long to wait before reconnecting on disconnect.
            yield f"retry: {retry_timeout}\n\n"

            # Keep socket backpressure attached to the producer. One queued
            # event is enough to race heartbeat delivery without accumulating
            # an entire run when the client stops reading.
            queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=1)
            end_of_stream = object()

            async def _pump_events() -> None:
                try:
                    async for event in event_generator:
                        await queue.put(event)
                except asyncio.CancelledError as exc:
                    # Cleanup cancels the pump while the queue may be full.
                    # Never wait to enqueue a cancellation or EOF in that case.
                    if pump_task is not None and pump_task.cancelling():
                        raise
                    # A source can itself report cancellation; the consumer
                    # must observe it rather than wait until connection timeout.
                    await queue.put(exc)
                except BaseException as exc:  # noqa: BLE001 — surface producer failures through the stream
                    await queue.put(exc)
                else:
                    await queue.put(end_of_stream)

            pump_task = asyncio.create_task(_pump_events())
            draft_withholder = LiveDraftWithholder()
            while True:
                elapsed = time.monotonic() - connection_start
                remaining = connection_timeout - elapsed
                if remaining <= 0:
                    logger.warning(
                        f"SSE connection timed out after {connection_timeout}s (root_call_id={last_root_call_id})",
                    )
                    error_event = create_error_event(
                        TimeoutError(f"SSE connection timed out after {connection_timeout}s"),
                        call_id=last_root_call_id,
                    )
                    if last_root_call_id:
                        error_event["root_call_id"] = last_root_call_id
                    error_event["seq"] = _next_terminal_seq()
                    yield _encode_sse_frame(error_event)
                    if not pump_task.done():
                        pump_task.cancel()
                        with contextlib.suppress(BaseException):
                            await pump_task
                    await _handle_stream_disconnect()
                    return

                wait_timeout = min(max(heartbeat_interval, 0.001), remaining)
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=wait_timeout)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
                    continue

                if item is end_of_stream:
                    break
                if isinstance(item, BaseException):
                    raise item
                event = item

                # Handle Event objects
                if isinstance(event, Event):
                    # Track the root call_id so error events can be attributed
                    if event.root_call_id:
                        last_root_call_id = event.root_call_id
                    elif not event.parent_call_id and not last_root_call_id:
                        last_root_call_id = event.call_id

                    if event.seq is None:
                        raise ValueError(f"Event missing seq (call_id={event.call_id}, type={event.type.value})")

                    if not include_trace_phases and is_trace_phase_event(event):
                        _record_emitted_seq(event.seq)
                        continue

                    event_data = await draft_withholder.project(event_to_public_dict(event))
                    _record_emitted_seq(event.seq)

                    # Send as SSE data event
                    yield _encode_sse_frame(event_data)

                else:
                    # A plain payload is the complete wire frame, so it must not be
                    # depth-truncated; nested event content sits below several
                    # envelope levels (e.g. conversation stream snapshots/updates).
                    safe_event = safe_json_serialize(event, max_depth=None)
                    if isinstance(safe_event, dict):
                        safe_event = dict(safe_event)
                        safe_event.setdefault("seq", seq)
                        _record_emitted_seq(safe_event.get("seq"))
                    seq += 1
                    yield _encode_sse_frame(safe_event)

        except asyncio.CancelledError:
            # Client disconnected — either cancel the backing call or only
            # detach from it, depending on how the stream was constructed.
            logger.debug(f"SSE stream cancelled (client disconnect, root_call_id={last_root_call_id})")
            _record_sse_metric("increment", "sse.disconnects", tags=["reason:cancelled"])
            await _handle_stream_disconnect()
            raise
        except GeneratorExit:
            logger.debug(f"SSE generator exit (client disconnect, root_call_id={last_root_call_id})")
            _record_sse_metric("increment", "sse.disconnects", tags=["reason:generator_exit"])
            loop = _get_running_loop_or_none()
            if loop is not None:
                with contextlib.suppress(RuntimeError):
                    loop.create_task(_handle_stream_disconnect())
            raise
        except Exception as e:
            logger.error(f"Error in SSE event stream: {e}", exc_info=True)
            _record_sse_metric("increment", "sse.disconnects", tags=["reason:error"])

            # Send standardized error event using the tracked root call_id so the
            # frontend can match it to the active operation and clear loading state.
            # create_error_event classifies failures and controls unknown error wording.
            error_event = create_error_event(e, call_id=last_root_call_id)  # codeql[py/stack-trace-exposure]
            if last_root_call_id:
                error_event["root_call_id"] = last_root_call_id
            error_event["seq"] = _next_terminal_seq()
            yield _encode_sse_frame(error_event)
        finally:
            if sse_lease is not None:
                sse_lease.release()
            if pump_task is not None and not pump_task.done():
                pump_task.cancel()
                with contextlib.suppress(BaseException):
                    await pump_task
            _sse_duration = time.perf_counter() - _sse_start
            _record_sse_metric("histogram", "sse.duration_seconds", _sse_duration)
            _record_sse_metric("increment", "sse.connections_closed")

    # Return StreamingResponse with proper SSE configuration. Construction can
    # fail before ASGI receives the response, so keep lease cleanup in this
    # frame as well as in the stream and response call lifecycles.
    try:
        return _LeaseOwnedStreamingResponse(
            sse_event_stream(),
            sse_lease=sse_lease,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except BaseException:
        if sse_lease is not None:
            sse_lease.release()
        raise
