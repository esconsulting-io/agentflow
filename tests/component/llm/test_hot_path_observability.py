"""Tests for PR C: hot-path observability deferral.

Covers:
- ``_emit_llm_histograms_async`` defers DogStatsD emission to a background
  task via ``fire_and_forget`` so the caller returns immediately.
- ``_wrap_stream_with_metrics`` fallback token counter runs on a thread via
  ``asyncio.to_thread`` instead of blocking the event loop when the provider
  omits usage data.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from framework.llm import litellm_service
from framework.llm.litellm_service import LiteLLMService, _emit_llm_histograms_async


class _RecordingClient:
    """Fake DogStatsD client that captures every emission."""

    def __init__(self) -> None:
        self.histograms: list[tuple[str, float, list[str] | None]] = []
        self.counters: list[tuple[str, int, list[str] | None]] = []

    def histogram(self, metric: str, value: float, tags: list[str] | None = None) -> None:
        self.histograms.append((metric, value, tags))

    def increment(self, metric: str, value: int = 1, tags: list[str] | None = None) -> None:
        self.counters.append((metric, value, tags))


@pytest.mark.asyncio
async def test_emit_llm_histograms_async_runs_in_background():
    """Emission is deferred: the helper returns before histograms land."""
    recording = _RecordingClient()

    with patch("framework.observability.metrics.MetricsClient.get", return_value=recording):
        _emit_llm_histograms_async(
            model="openai/gpt-5.4",
            histograms={"llm.input_tokens": 42.0, "llm.output_tokens": 7.0},
            counters={"llm.calls": 1},
        )

        # Before yielding control, the background task hasn't run yet —
        # this proves the helper is actually deferring and not synchronously
        # calling histogram under the hood.
        assert recording.histograms == []
        assert recording.counters == []

        # Yielding once is enough for the fire-and-forget task to run.
        await asyncio.sleep(0)

    # After the loop yields, the background task has executed.
    histogram_names = [h[0] for h in recording.histograms]
    assert "llm.input_tokens" in histogram_names
    assert "llm.output_tokens" in histogram_names
    assert ("llm.calls", 1, ["model:openai/gpt-5.4"]) in recording.counters


@pytest.mark.asyncio
async def test_emit_llm_histograms_async_tolerates_metrics_client_error():
    """A broken metrics client must never raise back to the caller."""

    class BoomClient:
        def histogram(self, *args, **kwargs):  # noqa: ARG002
            raise ConnectionError("dogstatsd socket closed")

        def increment(self, *args, **kwargs):  # noqa: ARG002
            raise ConnectionError("dogstatsd socket closed")

    with patch("framework.observability.metrics.MetricsClient.get", return_value=BoomClient()):
        _emit_llm_histograms_async(
            model="openai/gpt-5.4",
            histograms={"llm.input_tokens": 100.0},
            counters={"llm.calls": 1},
        )
        # If the background task raises, it should be caught inside the
        # helper's inner _emit function — the caller never sees it.
        await asyncio.sleep(0)
        await asyncio.sleep(0)


def test_emit_llm_histograms_async_swallows_scheduling_errors_off_loop():
    """Called from a sync context with no running event loop,
    ``fire_and_forget`` raises ``RuntimeError`` from
    ``asyncio.create_task``. The helper must swallow this so the caller —
    most notably the stream-wrap finally block — always proceeds to span
    cleanup and doesn't mask the original exception that triggered the
    finally.
    """

    def raise_scheduling_error(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("no running event loop")

    with patch.object(litellm_service, "fire_and_forget", side_effect=raise_scheduling_error):
        # Must not raise even though fire_and_forget blew up.
        _emit_llm_histograms_async(
            model="openai/gpt-5.4",
            histograms={"llm.input_tokens": 10.0},
        )


def test_emit_llm_histograms_async_closes_coroutine_on_scheduling_failure(recwarn):
    """Regression for the Bugbot finding: when ``fire_and_forget``
    raises, the inner ``_emit`` coroutine object must be explicitly
    closed so Python's GC doesn't emit a
    "coroutine '_emit' was never awaited" ``RuntimeWarning``.
    """
    import gc
    import warnings

    def raise_scheduling_error(coro, **kwargs):  # noqa: ARG001
        # Simulate create_task failing (e.g., no running loop). We
        # receive the coroutine but do NOT await or close it — the
        # helper must handle cleanup itself.
        raise RuntimeError("no running event loop")

    with warnings.catch_warnings():
        warnings.simplefilter("always")
        with patch.object(litellm_service, "fire_and_forget", side_effect=raise_scheduling_error):
            _emit_llm_histograms_async(
                model="openai/gpt-5.4",
                histograms={"llm.input_tokens": 10.0},
            )
        # Force a GC pass so any still-referenced coroutine object
        # gets finalized. If the helper didn't close it, Python emits
        # a ``RuntimeWarning: coroutine '_emit' was never awaited``.
        gc.collect()

    coroutine_warnings = [
        w for w in recwarn.list if issubclass(w.category, RuntimeWarning) and "was never awaited" in str(w.message)
    ]
    assert not coroutine_warnings, f"Expected no coroutine-leak warnings, got: {coroutine_warnings}"


@pytest.mark.asyncio
async def test_wrap_stream_with_metrics_fallback_token_counter_uses_to_thread():
    """When the provider omits usage, fallback counting must not block the loop.

    We install a fake ``_litellm_token_counter`` that records whether it
    ran on the main thread or a worker thread, and assert it ran off the
    main event loop thread (which is what ``asyncio.to_thread`` guarantees).
    """
    import threading

    main_thread = threading.current_thread()
    observed_threads: list[threading.Thread] = []

    def fake_counter(*, model: str, messages: list[dict] | None = None, text: str | None = None) -> int:  # noqa: ARG001
        observed_threads.append(threading.current_thread())
        return 123

    service = LiteLLMService()

    async def empty_stream():
        if False:
            yield  # make it an async generator without any actual chunks

    # Minimal context so _wrap_stream_with_metrics won't try add_llm_metrics.
    ctx = MagicMock()
    ctx.cancellation_token = None
    # add_llm_metrics attribute exists but the completed-without-usage path
    # means we hit the fallback branch before reaching it. The MagicMock
    # default will accept any call.
    ctx.get_llm_metrics = MagicMock(return_value={})

    with (
        patch.object(litellm_service, "_litellm_token_counter", side_effect=fake_counter),
        # Avoid real tenant-spend recording and DD emission.
        patch.object(litellm_service, "record_tenant_spend", new=_async_noop),
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=empty_stream(),
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            context=ctx,
            stream=True,
        )

        # Drain the (empty) stream to trigger the finally block.
        async for _ in wrapped:
            pass

    # The fallback counter must have run, and on a NON-main thread.
    assert observed_threads, "fallback token counter never ran"
    assert all(t is not main_thread for t in observed_threads), (
        "fallback token counter ran on main thread — expected asyncio.to_thread"
    )


async def _async_noop(*args: Any, **kwargs: Any) -> None:  # noqa: ARG001
    """Stand-in for record_tenant_spend in tests."""
    return None
