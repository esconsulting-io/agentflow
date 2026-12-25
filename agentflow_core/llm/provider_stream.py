# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
"""Own provider stream lifetimes, first-chunk reads, idle deadlines and cleanup."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
import inspect
from typing import Any

from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.cancellation import OperationCancelled
from agentflow_core.llm.llm_clock import llm_clock
from agentflow_core.llm.providers.errors import (
    ProviderAcceptedStreamError,
    ProviderTransportError,
    sdk_transient_errors,
)
from agentflow_core.llm.usage_helpers import (
    count_local_tokens,
    usage_field,
)
from agentflow_core.observability import llmobs
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.llmobs import LLMObsSpanHandle
from agentflow_core.observability.metrics import MetricsClient as _MC
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.async_tasks import await_cancellation_safe, fire_and_forget

logger = get_logger()


async def _close_async_resource(resource: Any) -> None:
    """Close a provider stream resource; cancellation waits for the close, then propagates."""
    close = getattr(resource, "aclose", None) or getattr(resource, "close", None)
    if not callable(close):
        return

    async def finish_close() -> None:
        try:
            maybe_awaitable = close()
            if inspect.isawaitable(maybe_awaitable):
                await maybe_awaitable
        except Exception as exc:  # noqa: BLE001 — closing a finished stream must not mask the caller's outcome
            logger.warning(
                "Closing LLM stream resource failed",
                event="llm.stream.close_failed",
                data={"resource_type": type(resource).__name__, "error_type": type(exc).__name__},
                exc_info=True,
            )

    await await_cancellation_safe(finish_close())


async def _read_provider_stream_chunk(iterator: Any, *, provider_accepted: bool) -> Any:
    try:
        return await iterator.__anext__()
    except (ProviderTransportError, *sdk_transient_errors()) as exc:
        if provider_accepted and not isinstance(exc, ProviderAcceptedStreamError):
            raise ProviderAcceptedStreamError("Provider stream failed after accepting the generation") from exc
        raise


class _PrefetchedAsyncStream:
    """Replay one prefetched chunk before continuing the provider iterator."""

    def __init__(
        self, iterator: Any, first_chunk: Any = None, *, exhausted: bool = False, provider_accepted: bool = False
    ) -> None:
        self._iterator = iterator
        self._first_chunk = first_chunk
        self._has_first_chunk = not exhausted
        self._closed = False
        self._provider_accepted = provider_accepted

    def __aiter__(self):
        return self

    @property
    def provider_accepted(self) -> bool:
        return self._provider_accepted

    async def __anext__(self):
        if self._has_first_chunk:
            self._has_first_chunk = False
            return self._first_chunk
        return await _read_provider_stream_chunk(self._iterator, provider_accepted=self._provider_accepted)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await _close_async_resource(self._iterator)


async def _prime_async_stream(stream: Any, *, provider_accepted: bool = False) -> _PrefetchedAsyncStream:
    """Open a lazy provider wrapper before handing it to retry/metrics code.

    Several LiteLLM adapters return a lazy stream object from
    ``acompletion``; the HTTP request is not issued until the first
    ``__anext__``. Prefetching one chunk keeps provider-open timing inside its
    capture context and makes transient open failures retryable at the same
    boundary as eager adapters.

    Native chat has accepted HTTP before priming. A lazy SDK establishes
    acceptance on its first raw event. Retain that distinction through later
    reads so a pre-public-output failure cannot silently resend a generation.
    """
    iterator = stream.__aiter__()
    try:
        first_chunk = await _read_provider_stream_chunk(iterator, provider_accepted=provider_accepted)
    except StopAsyncIteration:
        return _PrefetchedAsyncStream(iterator, exhausted=True, provider_accepted=provider_accepted)
    except BaseException:
        await _close_async_resource(iterator)
        raise
    return _PrefetchedAsyncStream(iterator, first_chunk, provider_accepted=True)


class _LLMSlotStream:
    """Async iterator that releases the LLM slot even if closed before iteration."""

    def __init__(self, stream: Any, release_slot: Callable[[], None]) -> None:
        self._stream = stream
        self._release_slot = release_slot
        self._iterator: Any | None = None
        self._released = False

    def __aiter__(self):
        # The wrapped provider iterator is lazy so closing an unconsumed
        # stream can still release the slot without touching provider state;
        # ``aclose`` is idempotent through ``_released`` for that pre-iteration
        # case and for normal stream completion/error paths.
        if self._iterator is None:
            self._iterator = self._stream.__aiter__()
        return self

    async def __anext__(self):
        if self._iterator is None:
            self._iterator = self._stream.__aiter__()
        try:
            return await self._iterator.__anext__()
        except StopAsyncIteration:
            await self.aclose()
            raise
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            await _close_async_resource(self._stream)
        finally:
            self._release_slot()


class _ManagedStream:
    """Close an unstarted stream; after iteration, its metrics finalizer owns cleanup.

    An unstarted-close callback, when supplied, owns provider cleanup too. This
    lets receipt collection outlive cancellation of the user-facing iterator.
    """

    def __init__(
        self,
        stream: Any,
        cleanup: Any,
        on_unstarted_close: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        self._stream = stream
        self._cleanup = cleanup
        self._on_unstarted_close = on_unstarted_close
        self._iterator: Any | None = None
        self._closed = False
        self._started = False

    def __aiter__(self):
        if self._iterator is None:
            self._iterator = self._stream.__aiter__()
        return self

    async def __anext__(self):
        if self._iterator is None:
            self._iterator = self._stream.__aiter__()
        self._started = True
        try:
            return await self._iterator.__anext__()
        except StopAsyncIteration:
            await self.aclose()
            raise
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if not self._started and self._on_unstarted_close is not None:
                try:
                    maybe_awaitable = self._on_unstarted_close()
                    if inspect.isawaitable(maybe_awaitable):
                        await maybe_awaitable
                except OperationCancelled:
                    # The metrics iterator transfers provider accounting to its
                    # finalizer before propagating cooperative cancellation.
                    pass
                except Exception:  # noqa: BLE001 - cleanup must continue.
                    logger.error(
                        "Failed to run unstarted LLM stream cleanup callback",
                        exc_info=True,
                        event="llm.stream_unstarted_close.failed",
                    )
        finally:
            try:
                await _close_async_resource(self._stream)
            finally:
                if not self._started and self._on_unstarted_close is None:
                    await _close_async_resource(self._cleanup)


class _StreamSlotHandle:
    """Transfer all acquired permits to the returned provider iterator."""

    def __init__(self, permits: contextlib.ExitStack) -> None:
        self._permits = permits
        self.slot_stream: _LLMSlotStream | None = None

    def attach(self, stream: Any) -> _LLMSlotStream:
        self.slot_stream = _LLMSlotStream(stream, self._permits.pop_all().close)
        return self.slot_stream


def _join_completion_text(
    collected_content: list[str],
    collected_reasoning: list[str],
    tool_call_slots: dict[int | str, dict[str, Any]],
) -> str:
    """Reassemble the full completion text a stream produced for token counting.

    The model's output is the visible answer, its reasoning, and any tool-call
    names + arguments — all three carry output tokens the provider would have
    billed, so the fallback must count every part, not just visible content.
    """
    parts: list[str] = [*collected_content, *collected_reasoning]
    for slot in tool_call_slots.values():
        name = slot.get("function", {}).get("name")
        if name:
            parts.append(name)
        parts.extend(slot.get("_argument_parts", ()))
    return "".join(parts)


def _count_stream_fallback_tokens(*, model: str, messages: list[dict], output_text: str) -> tuple[int, int]:
    """Count input (prompt) and output (completion) tokens for a stream that
    reported no provider usage object. Runs off the event loop via
    ``asyncio.to_thread`` because tiktoken encoding is synchronous and slow.
    """
    input_tokens = count_local_tokens(model=model, messages=messages)
    output_tokens = count_local_tokens(model=model, text=output_text) if output_text else 0
    return input_tokens, output_tokens


def _emit_llm_histograms_async(
    *,
    model: str,
    histograms: dict[str, float],
    counters: dict[str, int] | None = None,
) -> None:
    """Defer DogStatsD emission off the LLM hot path (8-9 metrics per
    request × ~20-100μs each adds up to ~1ms gating the caller). Both
    the metric send and the scheduling itself are guarded — scheduling
    can raise RuntimeError from a sync finally block outside a running
    loop, and span cleanup must always proceed.
    """
    tags = [f"model:{model}"]

    async def _emit() -> None:
        try:
            client = _MC.get()
            for name, value in histograms.items():
                client.histogram(name, value, tags=tags)
            if counters:
                for name, value in counters.items():
                    client.increment(name, value, tags=tags)
        except Exception as exc:  # noqa: BLE001 — metrics failure must not bubble
            logger.warning(
                "LLM metrics emission failed",
                event="llm.metrics.emit_failed",
                data={"model": model, **exception_log_data(exc)},
                exc_info=True,
            )

    coro = _emit()
    try:
        fire_and_forget(coro, description="llm metrics emission")
    except Exception:  # noqa: BLE001 — scheduling failure must not bubble
        logger.warning("Scheduling LLM metrics emission failed", event="llm.metrics_schedule_failed", exc_info=True)
        coro.close()  # avoid "coroutine never awaited" RuntimeWarning


class StreamIdleTimeout(TimeoutError):
    """Raised when a streaming LLM response times out waiting for a chunk.

    The ``asyncio.wait_for`` around ``create_response`` only bounds stream
    *opening*; this fires when the provider opened the stream but then went
    silent. The pre-first-chunk wait is bounded by the larger
    ``LLM_STREAM_FIRST_CHUNK_TIMEOUT`` (server-side reasoning is legitimately
    silent); every gap after the first chunk is bounded by the tighter
    ``LLM_STREAM_IDLE_TIMEOUT``. On the Responses path both budgets bound the
    gap between *raw Responses events* (see ``_ResponsesEventHeartbeat``), so this
    only fires when the provider connection itself has gone quiet — never
    because the stream adapter was consuming events without yielding.
    Subclasses ``TimeoutError`` so existing timeout handling treats it as
    one, while the distinct type lets callers tell a provider stall apart
    from an open timeout.
    """

    def __init__(self, model_name: str, timeout_seconds: float, stage: str, *, provider_accepted: bool = False) -> None:
        self.provider_accepted = provider_accepted
        self.model_name = model_name
        self.timeout_seconds = timeout_seconds
        self.stage = stage
        if stage == "first_chunk":
            message = f"Streaming response for model {model_name!r} timed out waiting for first chunk"
        else:
            message = f"Streaming response for model {model_name!r} stalled between chunks"
        super().__init__(f"{message}: no chunk for {timeout_seconds:g}s")


class _ResponsesEventHeartbeat:
    """Raw Responses-event heartbeat for streams whose adapter can stay silent.

    ``_adapt_responses_stream`` consumes raw Responses events without yielding
    an adapted chunk during reasoning episodes without summary text and while waiting
    for a late function-call identity. Measuring idleness against *adapted* chunks would declare
    those healthy streams stalled, so the adapter marks this heartbeat on every
    raw event it consumes and ``_await_stream_chunk`` bounds idleness against
    the Responses-event heartbeat instead.
    """

    __slots__ = ("event_count", "last_event_at", "last_event_type")

    def __init__(self) -> None:
        self.last_event_at = llm_clock().perf_counter()
        self.last_event_type: str | None = None
        self.event_count = 0

    def mark_event_seen(self, event_type: str | None) -> None:
        self.last_event_at = llm_clock().perf_counter()
        self.last_event_type = event_type
        self.event_count += 1

    def seconds_since_last_event(self) -> float:
        return llm_clock().perf_counter() - self.last_event_at


async def _await_stream_chunk(
    stream_iter: AsyncIterator[Any],
    *,
    model: str,
    timeout: float,  # noqa: ASYNC109  # ASYNC-1[owned-deadline]: per-chunk idle budget re-armed by the Responses heartbeat
    stage: str,
    responses_event_heartbeat: _ResponsesEventHeartbeat | None,
    provider_accepted: bool = False,
) -> Any:
    """Await the next stream chunk, bounding idleness by Responses events.

    Without ``responses_event_heartbeat`` (chat-completions path, where litellm chunks ARE
    the raw stream events) this is ``asyncio.wait_for`` with a typed
    timeout: no chunk for ``timeout`` seconds raises ``StreamIdleTimeout``.

    With ``responses_event_heartbeat`` (Responses path) the budget bounds the gap
    since the last raw Responses event. When the wait outlives ``timeout`` while
    raw Responses events are still arriving, the stream is alive and the adapter is just
    legitimately silent — the wait continues and a one-shot rescue metric
    records that the adapted-chunk bound alone would have killed a healthy
    stream. Only when raw Responses events themselves stop for ``timeout`` seconds is
    the stream declared stalled.

    Raises ``StopAsyncIteration`` when the stream is exhausted, mirroring
    ``stream_iter.__anext__()``.
    """
    next_chunk = asyncio.ensure_future(stream_iter.__anext__())
    wait_started = llm_clock().perf_counter()
    events_at_wait_start = responses_event_heartbeat.event_count if responses_event_heartbeat is not None else 0
    rescue_emitted = False
    try:
        while True:
            remaining = timeout
            if responses_event_heartbeat is not None:
                remaining = timeout - responses_event_heartbeat.seconds_since_last_event()
            done, _pending = await asyncio.wait({next_chunk}, timeout=max(remaining, 0.0))
            if done:
                return next_chunk.result()
            if responses_event_heartbeat is None or responses_event_heartbeat.seconds_since_last_event() >= timeout:
                _emit_llm_histograms_async(
                    model=model,
                    histograms={},
                    counters={"llm.stream.idle_timeout": 1},
                )
                raise StreamIdleTimeout(
                    model,
                    timeout,
                    stage,
                    provider_accepted=provider_accepted
                    or (responses_event_heartbeat is not None and responses_event_heartbeat.event_count > 0),
                )
            adapter_silent_for = llm_clock().perf_counter() - wait_started
            if not rescue_emitted and adapter_silent_for >= timeout:
                rescue_emitted = True
                _emit_llm_histograms_async(
                    model=model,
                    histograms={"llm.stream.adapter_silent_seconds": adapter_silent_for},
                    counters={"llm.stream.adapter_silent_rescue": 1},
                )
                logger.warning(
                    f"Stream for model '{model}' produced no adapted chunk for "
                    f"{adapter_silent_for:.1f}s (budget {timeout:g}s, stage {stage}) but raw Responses "
                    f"events are still arriving "
                    f"({responses_event_heartbeat.event_count - events_at_wait_start} raw events this gap, "
                    f"last type {responses_event_heartbeat.last_event_type!r} "
                    f"{responses_event_heartbeat.seconds_since_last_event():.1f}s ago); continuing to wait",
                    event="llm.stream.adapter_silent_rescue",
                )
    finally:
        if not next_chunk.done():
            next_chunk.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await next_chunk


def _stream_chunk_has_terminal_provider_evidence(chunk: Any, usage: Any) -> bool:
    choices = usage_field(chunk, "choices")
    if isinstance(choices, list) and any(usage_field(choice, "finish_reason") is not None for choice in choices):
        return True
    return usage is not None and (not isinstance(choices, list) or not choices)


def _emit_stream_open_metrics(span: Any, *, model: str, duration: float) -> None:
    # This is provider stream-open latency, not TTFT; keep it out of llm.ttft_seconds.
    span.set_tag("llm.stream_open_seconds", duration)
    _emit_llm_histograms_async(
        model=model,
        histograms={"llm.stream_open_seconds": duration},
        counters={"llm.calls": 1},
    )


async def _finish_unstarted_stream(
    *,
    metrics_stream: AsyncIterator[Any],
    slot_stream: Any,
    span_cm: Any,
    llmobs_span_handle: LLMObsSpanHandle | None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None,
    record_unconsumed: Callable[[], Awaitable[None]],
) -> None:
    """Settle a stream the caller never iterated: drain an armed attempt, else record it unconsumed and close it."""
    try:
        if provider_dispatch_attempt is not None:
            async for _chunk in metrics_stream:
                pass
            return
        await record_unconsumed()
    finally:
        if provider_dispatch_attempt is None:
            await _close_async_resource(slot_stream)
        with contextlib.suppress(Exception):
            span_cm.__exit__(None, None, None)
        if llmobs_span_handle is not None:
            llmobs.finish_llm_span(llmobs_span_handle)
