"""SSE response construction: frame encoding, heartbeat and timeout handling, and lease-owned streaming responses."""

import asyncio
from collections.abc import AsyncIterator
import contextlib
import json
import time
from typing import Any

import anyio
from fastapi.responses import StreamingResponse

from agentflow_core import cancellation
from agentflow_core.config.settings import settings
from agentflow_core.models.executable import Event
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import MetricsClient as _SSEMetrics
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.streaming.artifact_draft_projection import LiveDraftWithholder
from agentflow_core.streaming.capacity import SseSlotLease
from agentflow_core.streaming.event_json import create_error_event, event_to_public_dict, is_trace_phase_event
from agentflow_core.utils.async_tasks import cancel_and_drain
from agentflow_core.utils.serialization import safe_json_serialize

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
    if payload.get("type") == "stream_detached":
        # This delivery notice has no replay position. Preserve the last id received by the browser.
        return None
    return (
        _coerce_sse_id(payload.get("sse_id"))
        or _coerce_sse_id(payload.get("event_id"))
        or _coerce_sse_id(payload.get("seq"))
    )


def _encode_sse_frame(payload: Any, *, include_id: bool = True, named_events: bool = False) -> str:
    """Serialize a payload into an SSE frame with ``id:`` when available."""
    event_id = _extract_sse_id(payload) if include_id else None
    data = _SSE_JSON_ENCODER.encode(payload)
    event_line = ""
    if named_events and isinstance(payload, dict) and isinstance(event_type := payload.get("type"), str):
        if any(char in event_type for char in "\r\n\x00"):
            raise ValueError("SSE event type must not contain control delimiters")
        event_line = f"event: {event_type}\n"
    if event_id is not None:
        return f"{event_line}id: {event_id}\ndata: {data}\n\n"
    return f"{event_line}data: {data}\n\n"


# Upper bound for each disconnect cleanup step (root-call cancellation, source
# drain and close). Cleanup is shielded from the disconnect's cancellation, so
# this bound is what keeps a stuck step from holding the request task open.
_SSE_CLEANUP_TIMEOUT_SECONDS = 5.0


async def _shielded_bounded_cleanup(
    cleanup: Any, *, step: str, timeout_seconds: float = _SSE_CLEANUP_TIMEOUT_SECONDS
) -> None:
    """Run one cleanup coroutine to completion or its deadline, despite cancellation.

    Starlette cancels the response task group when the client disconnects, and
    anyio re-delivers that cancellation at every await. The anyio shield stops
    the re-delivery; the loop absorbs native ``Task.cancel()``. A cancellation
    received meanwhile is re-raised once the step settles, so callers still
    unwind. A step still running at the deadline is cancelled and left to finish.
    """
    task = asyncio.ensure_future(cleanup)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    cancelled: asyncio.CancelledError | None = None
    with anyio.CancelScope(shield=True):
        while not task.done() and (remaining := deadline - loop.time()) > 0:
            try:
                await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
    if not task.done():
        task.cancel()
        logger.warning(
            "SSE cleanup step timed out",
            event="sse.cleanup_timeout",
            data={"step": step, "timeout_seconds": timeout_seconds},
        )
    elif not task.cancelled() and (exc := task.exception()) is not None:
        logger.warning(
            "SSE cleanup step failed",
            event="sse.cleanup_failed",
            data={"step": step, "error_type": type(exc).__name__},
        )
    if cancelled is not None:
        raise cancelled


SSE_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}
}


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


class _SseEventStream:
    """State and steps for one SSE stream produced by ``create_sse_response``."""

    def __init__(
        self,
        event_generator: AsyncIterator[Any],
        *,
        retry_timeout: int,
        connection_timeout: int,
        cancel_on_disconnect: bool,
        heartbeat_interval: float,
        sse_lease: SseSlotLease | None,
        include_trace_phases: bool,
        journaled: bool,
        named_events: bool,
    ) -> None:
        self.event_generator = event_generator
        self.retry_timeout = retry_timeout
        self.connection_timeout = connection_timeout
        self.cancel_on_disconnect = cancel_on_disconnect
        self.heartbeat_interval = heartbeat_interval
        self.sse_lease = sse_lease
        self.include_trace_phases = include_trace_phases
        self.journaled = journaled
        self.named_events = named_events
        self.sse_metrics: Any | None = None
        self.sse_start = 0.0
        self.connection_start = 0.0
        self.seq = 0  # fallback sequencing for non-Event payloads only
        self.last_emitted_seq: int | None = None
        self.last_root_call_id: str | None = None  # track for error event attribution
        self.pump_task: asyncio.Task[None] | None = None
        self.end_of_stream = object()

    def _record_sse_metric(self, method_name: str, *args: Any, **kwargs: Any) -> None:
        if self.sse_metrics is None:
            return
        with contextlib.suppress(Exception):
            getattr(self.sse_metrics, method_name)(*args, **kwargs)

    async def _handle_stream_disconnect(self) -> None:
        """Best-effort cleanup when the client disconnects.

        Admin wildcard (no owner kwargs) is correct here: this handler is
        cancelling the very call_id it opened the stream with, so there's
        no cross-tenant risk. Re-reading ContextVars at disconnect time
        would be fragile — FastAPI may have torn them down by the time
        the async generator observes the cancel.
        """
        if self.cancel_on_disconnect and self.last_root_call_id:
            await _shielded_bounded_cleanup(self._cancel_root_call(self.last_root_call_id), step="cancel_root_call")

    @staticmethod
    async def _cancel_root_call(root_call_id: str) -> None:
        try:
            await cancellation.cancel_call(root_call_id)
            logger.info(f"Cancelled agent execution {root_call_id} on client disconnect")
        except (ValueError, TypeError, RuntimeError) as exc:
            logger.warning(
                "SSE disconnect could not cancel root call",
                event="sse.disconnect_cancel_failed",
                data={"root_call_id": root_call_id, **exception_log_data(exc)},
            )

    def _record_emitted_seq(self, value: Any) -> None:
        if isinstance(value, int) and not isinstance(value, bool):
            self.last_emitted_seq = value if self.last_emitted_seq is None else max(self.last_emitted_seq, value)

    def _terminal_frame(self, exc: Exception) -> str:
        payload = create_error_event(exc, call_id=self.last_root_call_id)
        if self.last_root_call_id:
            payload["root_call_id"] = self.last_root_call_id
        payload["seq"] = (self.last_emitted_seq + 1) if self.last_emitted_seq is not None else self.seq
        return _encode_sse_frame(payload, include_id=not self.journaled, named_events=self.named_events)

    def _open_metrics(self) -> None:
        try:
            self.sse_metrics = _SSEMetrics.get()
            self._record_sse_metric("increment", "sse.connections_opened")
        except Exception as metrics_exc:  # noqa: BLE001 — metrics must never affect stream cleanup
            logger.debug(
                "SSE metrics unavailable",
                event="sse.metrics_unavailable",
                data=exception_log_data(metrics_exc),
                exc_info=True,
            )

    async def _pump_events(self, queue: asyncio.Queue[Any]) -> None:
        try:
            async for event in self.event_generator:
                await queue.put(event)
        except asyncio.CancelledError as exc:
            # Cleanup cancels the pump while the queue may be full.
            # Never wait to enqueue a cancellation or EOF in that case.
            if self.pump_task is not None and self.pump_task.cancelling():
                raise
            # A source can itself report cancellation; the consumer
            # must observe it rather than wait until connection timeout.
            await queue.put(exc)
        except BaseException as exc:  # noqa: BLE001 — surface producer failures through the stream
            logger.debug("Stream producer ended with an exception", exc_info=True)
            await queue.put(exc)
        else:
            await queue.put(self.end_of_stream)

    async def _event_frame(self, event: Event, draft_withholder: LiveDraftWithholder) -> str | None:
        """Encode an Event, or return None when it is a withheld trace phase."""
        # Track the root call_id so error events can be attributed
        if event.root_call_id:
            self.last_root_call_id = event.root_call_id
        elif not event.parent_call_id and not self.last_root_call_id:
            self.last_root_call_id = event.call_id

        if event.seq is None:
            raise ValueError(f"Event missing seq (call_id={event.call_id}, type={event.type.value})")

        if not self.include_trace_phases and is_trace_phase_event(event):
            self._record_emitted_seq(event.seq)
            return None

        event_data = await draft_withholder.project(event_to_public_dict(event))
        self._record_emitted_seq(event.seq)

        # Send as SSE data event
        return _encode_sse_frame(event_data, named_events=self.named_events)

    def _payload_frame(self, event: Any) -> str:
        # A plain payload is the complete wire frame, so it must not be
        # depth-truncated; nested event content sits below several
        # envelope levels (e.g. conversation stream snapshots/updates).
        safe_event = safe_json_serialize(event, max_depth=None)
        if isinstance(safe_event, dict):
            safe_event = dict(safe_event)
            if self.journaled and isinstance(root := safe_event.get("root_call_id"), str):
                self.last_root_call_id = root
            safe_event.setdefault("seq", self.seq)
            self._record_emitted_seq(safe_event.get("seq"))
        self.seq += 1
        return _encode_sse_frame(safe_event, named_events=self.named_events)

    async def _close_source(self) -> None:
        if self.pump_task is not None and not self.pump_task.done():
            await cancel_and_drain([self.pump_task])
        close = getattr(self.event_generator, "aclose", None)
        if close is not None:
            await close()

    async def _close(self) -> None:
        if self.sse_lease is not None:
            self.sse_lease.release()
        try:
            await _shielded_bounded_cleanup(self._close_source(), step="close_source")
        finally:
            _sse_duration = time.perf_counter() - self.sse_start
            self._record_sse_metric("histogram", "sse.duration_seconds", _sse_duration)
            self._record_sse_metric("increment", "sse.connections_closed")

    async def stream(self) -> AsyncIterator[str]:
        """Convert events to proper SSE format."""
        self.sse_start = time.perf_counter()
        self.connection_start = time.monotonic()

        try:
            self._open_metrics()

            # Send SSE retry directive before any data events so the client
            # knows how long to wait before reconnecting on disconnect.
            yield f"retry: {self.retry_timeout}\n\n"

            # Keep socket backpressure attached to the producer. One queued
            # event is enough to race heartbeat delivery without accumulating
            # an entire run when the client stops reading.
            queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=1)

            self.pump_task = asyncio.create_task(self._pump_events(queue))
            draft_withholder = LiveDraftWithholder()
            while True:
                elapsed = time.monotonic() - self.connection_start
                remaining = self.connection_timeout - elapsed
                if remaining <= 0:
                    logger.warning(
                        f"SSE connection timed out after {self.connection_timeout}s "
                        f"(root_call_id={self.last_root_call_id})",
                        event="sse.connection_timeout",
                    )
                    yield self._terminal_frame(
                        TimeoutError(f"SSE connection timed out after {self.connection_timeout}s")
                    )
                    await self._handle_stream_disconnect()
                    return

                wait_timeout = min(max(self.heartbeat_interval, 0.001), remaining)
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=wait_timeout)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
                    continue

                if item is self.end_of_stream:
                    break
                if isinstance(item, BaseException):
                    raise item

                # Handle Event objects
                if isinstance(item, Event):
                    frame = await self._event_frame(item, draft_withholder)
                    if frame is None:
                        continue
                    yield frame
                else:
                    yield self._payload_frame(item)

        except asyncio.CancelledError:
            # Client disconnected — either cancel the backing call or only
            # detach from it, depending on how the stream was constructed.
            logger.debug(f"SSE stream cancelled (client disconnect, root_call_id={self.last_root_call_id})")
            self._record_sse_metric("increment", "sse.disconnects", tags=["reason:cancelled"])
            await self._handle_stream_disconnect()
            raise
        except GeneratorExit:
            logger.debug(f"SSE generator exit (client disconnect, root_call_id={self.last_root_call_id})")
            self._record_sse_metric("increment", "sse.disconnects", tags=["reason:generator_exit"])
            await self._handle_stream_disconnect()
            raise
        except Exception as e:
            logger.error(
                "Error in SSE event stream",
                exc_info=True,
                event="sse.stream_failed",
                data={"root_call_id": self.last_root_call_id, **exception_log_data(e)},
            )
            self._record_sse_metric("increment", "sse.disconnects", tags=["reason:error"])

            # Send standardized error event using the tracked root call_id so the
            # frontend can match it to the active operation and clear loading state.
            # create_error_event classifies failures and controls unknown error wording.
            yield self._terminal_frame(e)
        finally:
            await self._close()


def create_sse_response(
    event_generator: AsyncIterator[Any],
    *,
    cancel_on_disconnect: bool,
    retry_timeout: int = 5000,
    connection_timeout: int = DEFAULT_SSE_CONNECTION_TIMEOUT,
    heartbeat_interval: float = DEFAULT_SSE_HEARTBEAT_INTERVAL,
    sse_lease: SseSlotLease | None = None,
    include_trace_phases: bool = False,
    journaled: bool = False,
    named_events: bool = False,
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
        cancel_on_disconnect: Required. True cancels the tracked root call when
            the client disconnects; false only detaches, for streams backed by
            detached background execution that continue after navigation.
        journaled: The producer owns replay positions. Transport errors leave the browser cursor intact.
        named_events: Emit an SSE event name from the payload's type, including terminal errors.
        sse_lease: Exact capacity lease owned by this response. Omit only when
            the caller did not acquire managed SSE capacity.
        include_trace_phases: When true, include internal trace-phase diagnostic
            events in the public SSE stream.

    Returns:
        StreamingResponse configured for SSE
    """

    sse_stream = _SseEventStream(
        event_generator,
        retry_timeout=retry_timeout,
        connection_timeout=connection_timeout,
        cancel_on_disconnect=cancel_on_disconnect,
        heartbeat_interval=heartbeat_interval,
        sse_lease=sse_lease,
        include_trace_phases=include_trace_phases,
        journaled=journaled,
        named_events=named_events,
    )
    # Return StreamingResponse with proper SSE configuration. Construction can
    # fail before ASGI receives the response, so keep lease cleanup in this
    # frame as well as in the stream and response call lifecycles.
    try:
        return _LeaseOwnedStreamingResponse(
            sse_stream.stream(),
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
