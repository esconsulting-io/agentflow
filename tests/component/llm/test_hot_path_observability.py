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
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from framework.cancellation import OperationCancelled
from framework.llm import litellm_service
from framework.llm.litellm_service import LiteLLMService, _emit_llm_histograms_async, _LLMSlotStream
from framework.services.execution_contract import TERMINAL_OUTCOME_BLOCKED


async def _async_noop(*args: Any, **kwargs: Any) -> None:  # noqa: ARG001
    return None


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
    response_metadata: dict = {}

    def fake_counter(*, model: str, messages: list[dict] | None = None, text: str | None = None) -> int:  # noqa: ARG001
        observed_threads.append(threading.current_thread())
        return 123

    service = LiteLLMService()
    service.enable_cost_tracking = False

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
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=empty_stream(),
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            context=ctx,
            stream=True,
            response_metadata=response_metadata,
        )

        # Drain the (empty) stream to trigger the finally block.
        async for _ in wrapped:
            pass

    # The fallback counter must have run, and on a NON-main thread.
    assert observed_threads, "fallback token counter never ran"
    assert all(t is not main_thread for t in observed_threads), (
        "fallback token counter ran on main thread — expected asyncio.to_thread"
    )
    spans = response_metadata["_trace_diagnostics"]["stream_model_response"]["spans"]
    stream_processing = next(span for span in spans if span["name"] == "stream_processing")
    assert stream_processing["parent_span_id"] is None
    assert all(span["success"] is True for span in spans)


@pytest.mark.asyncio
async def test_stream_observability_failure_does_not_mask_completed_stream():
    async def text_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            model="openai/gpt-5.4",
        )

    service = LiteLLMService()
    service.enable_cost_tracking = False
    response_metadata: dict[str, Any] = {}

    with (
        patch.object(litellm_service, "_record_llm_usage_event", new=_async_noop),
        patch.object(service, "_finalize_stream_llmobs", side_effect=RuntimeError("llmobs unavailable")),
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=text_stream(),
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            response_metadata=response_metadata,
        )
        chunks = [chunk async for chunk in wrapped]

    assert len(chunks) == 1
    spans = response_metadata["_trace_diagnostics"]["stream_model_response"]["spans"]
    stream_processing = next(span for span in spans if span["name"] == "stream_processing")
    assert stream_processing["success"] is True


@pytest.mark.asyncio
async def test_stream_accounting_cancellation_wins_over_stream_failure():
    async def failed_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="partial", reasoning_content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            model="openai/gpt-5.4",
        )
        raise RuntimeError("provider failed")

    service = LiteLLMService()
    service.enable_cost_tracking = False
    response_metadata: dict[str, Any] = {}

    with (
        patch.object(service, "_record_stream_usage_accounting", side_effect=asyncio.CancelledError()),
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=failed_stream(),
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            response_metadata=response_metadata,
        )
        with pytest.raises(asyncio.CancelledError):
            async for _ in wrapped:
                pass

    spans = response_metadata["_trace_diagnostics"]["stream_model_response"]["spans"]
    stream_processing = next(span for span in spans if span["name"] == "stream_processing")
    assert stream_processing["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_at", ["iterator", "slot", "observability", "blocked-iterator"])
async def test_stream_processing_closes_when_teardown_is_cancelled(cancel_at):
    primary_error = OperationCancelled("blocked_stream", terminal_outcome=TERMINAL_OUTCOME_BLOCKED)

    async def text_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            model="openai/gpt-5.4",
        )
        if cancel_at == "blocked-iterator":
            raise primary_error

    closed = []

    class ProviderIterator:
        def __init__(self):
            self.iterator = text_stream()

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await anext(self.iterator)

        async def aclose(self):
            closed.append("iterator")
            await self.iterator.aclose()
            if cancel_at in {"iterator", "blocked-iterator"}:
                raise asyncio.CancelledError("iterator cleanup cancelled")

    class ProviderCleanup:
        async def aclose(self):
            closed.append("slot")
            if cancel_at == "slot":
                raise asyncio.CancelledError("slot cleanup cancelled")

    semaphore = asyncio.BoundedSemaphore(1)
    await semaphore.acquire()
    slot = _LLMSlotStream(ProviderCleanup(), semaphore)
    service = LiteLLMService()
    service.enable_cost_tracking = False
    response_metadata: dict[str, Any] = {}
    span_cm = MagicMock()

    with (
        patch.object(litellm_service, "_record_llm_usage_event", new=_async_noop),
        patch.object(
            service, "_record_stream_usage_accounting", wraps=service._record_stream_usage_accounting
        ) as accounting,
        patch.object(
            service,
            "_finalize_stream_llmobs",
            side_effect=asyncio.CancelledError() if cancel_at == "observability" else None,
        ) as observability,
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=ProviderIterator(),
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            response_metadata=response_metadata,
            span_cm=span_cm,
            stream_cleanup=slot,
        )
        with pytest.raises(OperationCancelled if cancel_at == "blocked-iterator" else asyncio.CancelledError) as error:
            async for _ in wrapped:
                pass

    if cancel_at == "blocked-iterator":
        assert error.value is primary_error
        assert error.value.terminal_outcome == TERMINAL_OUTCOME_BLOCKED
    assert closed == ["iterator", "slot"]
    assert not semaphore.locked()
    accounting.assert_awaited_once()
    assert accounting.await_args.kwargs["last_chunk_usage"].prompt_tokens == 1
    assert accounting.await_args.kwargs["last_chunk_usage"].completion_tokens == 1
    span_cm.__exit__.assert_called_once_with(None, None, None)
    observability.assert_called_once()
    spans = response_metadata["_trace_diagnostics"]["stream_model_response"]["spans"]
    spans_by_name = {span["name"]: span for span in spans}
    assert spans_by_name["usage_cost_accounting"]["success"] is True
    assert spans_by_name["usage_cost_accounting"]["result"]["input_tokens"] == 1
    assert spans_by_name["usage_cost_accounting"]["result"]["output_tokens"] == 1
    assert spans_by_name["provider_stream_duration"]["success"] is (cancel_at == "observability")
    assert spans_by_name["stream_processing"]["success"] is False


def test_diagnostic_span_preserves_result_set_inside_context():
    response_metadata: dict[str, Any] = {}

    with litellm_service._diagnostic_span(
        response_metadata,
        "prepare_model_stream",
        "model_policy",
        "Model policy",
    ) as span:
        assert span is not None
        span["result"] = {"effective_model": "openai/gpt-5.4"}

    [recorded_span] = response_metadata["_trace_diagnostics"]["prepare_model_stream"]["spans"]
    assert recorded_span["result"] == {"effective_model": "openai/gpt-5.4"}


def test_diagnostic_span_allows_missing_response_metadata():
    with litellm_service._diagnostic_span(None, "prepare_model_stream", "model_policy", "Model policy") as span:
        assert span is None


@pytest.mark.asyncio
async def test_wrap_stream_with_metrics_records_trace_diagnostics():
    async def text_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="Hello", reasoning_content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            model="openai/gpt-5.4",
        )
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
            model="openai/gpt-5.4",
        )

    service = LiteLLMService()
    service.enable_cost_tracking = False
    response_metadata: dict[str, Any] = {}

    with (
        patch.object(litellm_service, "_record_llm_usage_event", new=_async_noop),
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=text_stream(),
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            reasoning_fields={"reasoning_mode": "effort", "reasoning_effort": "low", "reasoning_budget_tokens": None},
            response_metadata=response_metadata,
            tenant_id="tenant-a",
            service_tier="default",
            llmobs_operation="responses_api",
        )
        chunks = [chunk async for chunk in wrapped]

    assert len(chunks) == 2
    stream_diagnostics = response_metadata["_trace_diagnostics"]["stream_model_response"]
    expected_fields = {
        "operation": "responses_api",
        "effective_model": "openai/gpt-5.4",
        "service_tier": "default",
        "reasoning_effort": "low",
        "stream": True,
        "provider_chunk_count": 2,
        "emitted_chunk_count": 2,
        "output_chunk_count": 2,
        "input_tokens": 7,
        "output_tokens": 3,
        "reasoning_tokens": 0,
        "total_tokens": 10,
        "total_cost": 0.0,
    }
    assert expected_fields.items() <= stream_diagnostics["fields"].items()
    assert stream_diagnostics["fields"]["adapter_processing_ms"] >= 0
    assert stream_diagnostics["fields"]["stream_consumption_ms"] >= 0
    span_names = [span["name"] for span in stream_diagnostics["spans"]]
    assert span_names == [
        "first_chunk_wait",
        "post_answer_generation",
        "stream_drain",
        "provider_stream_duration",
        "usage_cost_accounting",
        "stream_processing",
    ]
    assert all(span["success"] is True for span in stream_diagnostics["spans"])

    # The whole stream contains the wait for its first chunk, not the reverse.
    # Parentage is decided by which span opens first, and these two overlap
    # without nesting — the wait ends on the first chunk while the stream span
    # runs until the iterator is drained. Opening them the wrong way round
    # reports a 386ms wait as the parent of a 766ms stream, which is what a
    # real trace showed. Asserted here rather than on hand-built spans because
    # only this path exercises the order the source actually opens them in.
    spans_by_name = {span["name"]: span for span in stream_diagnostics["spans"]}
    assert spans_by_name["first_chunk_wait"]["parent_span_id"] == spans_by_name["provider_stream_duration"]["span_id"]
    assert spans_by_name["provider_stream_duration"]["parent_span_id"] is None
    # Stream processing continues through accounting after the provider envelope
    # closes, so it is a sibling.
    assert spans_by_name["stream_processing"]["parent_span_id"] is None
    assert spans_by_name["stream_drain"]["parent_span_id"] == spans_by_name["provider_stream_duration"]["span_id"]
    assert (
        spans_by_name["post_answer_generation"]["parent_span_id"]
        == spans_by_name["provider_stream_duration"]["span_id"]
    )
    assert spans_by_name["usage_cost_accounting"]["parent_span_id"] == spans_by_name["stream_processing"]["span_id"]
    # It starts at the last content chunk and runs to the end of the stream, so
    # it can never begin before the first chunk arrived.
    assert spans_by_name["stream_drain"]["started_at"] >= spans_by_name["first_chunk_wait"]["started_at"]


@pytest.mark.asyncio
async def test_wrap_stream_serializes_streamed_tool_call_once():
    """A tool call streamed over many argument deltas serializes exactly once.

    Re-serializing ``collected_tool_calls`` per delta turned a single large
    tool argument into O(n²) ``model_dump``/dict-copy work on the token hot
    path. The accumulator must concatenate raw fragments by index and run
    ``_serialize_tool_call`` a single time at stream end — and the final
    serialized arguments must be the fully reassembled JSON.
    """
    from framework.llm.litellm_service import _serialize_tool_call
    from framework.observability import llmobs as llmobs_mod
    from framework.observability.llmobs import start_llm_span

    arg_fragments = [f'"k{i}":{i},' for i in range(200)]
    expected_arguments = '{"city":"Paris",' + "".join(arg_fragments) + '"done":true}'

    async def tool_call_stream():
        # First delta carries id + name + the opening of the arguments JSON.
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning_content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_abc",
                                function=SimpleNamespace(name="get_weather", arguments='{"city":"Paris",'),
                            )
                        ],
                    ),
                    finish_reason=None,
                )
            ]
        )
        # Continuation deltas omit id/name and stream only argument fragments.
        for fragment in [*arg_fragments, '"done":true}']:
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            reasoning_content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    index=0,
                                    id=None,
                                    function=SimpleNamespace(name=None, arguments=fragment),
                                )
                            ],
                        ),
                        finish_reason=None,
                    )
                ]
            )
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="tool_calls")]
        )

    serialize_calls: list[Any] = []

    def counting_serialize(tool_call: Any) -> dict[str, Any]:
        serialize_calls.append(tool_call)
        return _serialize_tool_call(tool_call)

    captured_output: list[Any] = []

    def recording_annotate(*, output_data: Any = None, **_kwargs: Any) -> None:
        captured_output.append(output_data)

    service = LiteLLMService()
    service.enable_cost_tracking = False
    llmobs_handle = start_llm_span(name="llm", model_name="openai/gpt-5.4")

    with (
        patch.object(litellm_service, "_serialize_tool_call", side_effect=counting_serialize),
        patch.object(litellm_service, "annotate_llmobs_span", side_effect=recording_annotate),
        patch.object(llmobs_mod, "llmobs_capture_content_enabled", return_value=True),
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=tool_call_stream(),
            messages=[{"role": "user", "content": "weather?"}],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            llmobs_span=llmobs_handle,
        )
        chunk_count = 0
        async for _ in wrapped:
            chunk_count += 1

    # Stream still yields every chunk incrementally (not buffered to one):
    # opening delta + every argument fragment + closing fragment + the
    # terminal finish_reason chunk.
    assert chunk_count == len(arg_fragments) + 3

    # The whole point: one serialization, not one-per-delta.
    assert len(serialize_calls) == 1, f"expected exactly 1 _serialize_tool_call, got {len(serialize_calls)}"

    # And the single serialization saw the fully reassembled tool call.
    serialized = _serialize_tool_call(serialize_calls[0])
    assert serialized["id"] == "call_abc"
    assert serialized["function"]["name"] == "get_weather"
    assert serialized["function"]["arguments"] == expected_arguments

    # The LLMObs output annotation received the correct final tool call.
    assert captured_output, "annotate_llmobs_span was never called with output_data"
    final_output = captured_output[-1]
    tool_calls = final_output[0]["tool_calls"]
    assert len(tool_calls) == 1
    assert tool_calls[0]["name"] == "get_weather"
    assert tool_calls[0]["arguments"] == expected_arguments


@pytest.mark.asyncio
async def test_wrap_stream_assigns_unidentified_tool_delta_to_single_open_slot():
    """Provider continuation deltas can omit both tool-call index and id."""
    from framework.observability import llmobs as llmobs_mod
    from framework.observability.llmobs import start_llm_span

    async def tool_call_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning_content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_abc",
                                function=SimpleNamespace(name="lookup", arguments='{"query":"'),
                            )
                        ],
                    ),
                    finish_reason=None,
                )
            ]
        )
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning_content=None,
                        tool_calls=[SimpleNamespace(function=SimpleNamespace(name=None, arguments='contoso"}'))],
                    ),
                    finish_reason=None,
                )
            ]
        )
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="tool_calls")]
        )

    captured_output: list[Any] = []

    def recording_annotate(*, output_data: Any = None, **_kwargs: Any) -> None:
        captured_output.append(output_data)

    service = LiteLLMService()
    service.enable_cost_tracking = False
    llmobs_handle = start_llm_span(name="llm", model_name="openai/gpt-5.4")

    with (
        patch.object(litellm_service, "annotate_llmobs_span", side_effect=recording_annotate),
        patch.object(llmobs_mod, "llmobs_capture_content_enabled", return_value=True),
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=tool_call_stream(),
            messages=[{"role": "user", "content": "look this up"}],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            llmobs_span=llmobs_handle,
        )
        async for _ in wrapped:
            pass

    tool_calls = captured_output[-1][0]["tool_calls"]
    assert len(tool_calls) == 1
    assert tool_calls[0]["name"] == "lookup"
    assert tool_calls[0]["arguments"] == '{"query":"contoso"}'


@pytest.mark.asyncio
async def test_wrap_stream_preserves_numeric_tool_call_order_for_llmobs():
    from framework.observability import llmobs as llmobs_mod
    from framework.observability.llmobs import start_llm_span

    async def tool_call_stream():
        for index, name in [(2, "second"), (10, "tenth")]:
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            reasoning_content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    index=index,
                                    id=f"call_{index}",
                                    function=SimpleNamespace(name=name, arguments="{}"),
                                )
                            ],
                        ),
                        finish_reason=None,
                    )
                ]
            )
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="tool_calls")]
        )

    captured_output: list[Any] = []

    def recording_annotate(*, output_data: Any = None, **_kwargs: Any) -> None:
        captured_output.append(output_data)

    service = LiteLLMService()
    service.enable_cost_tracking = False
    llmobs_handle = start_llm_span(name="llm", model_name="openai/gpt-5.4")

    with (
        patch.object(litellm_service, "annotate_llmobs_span", side_effect=recording_annotate),
        patch.object(llmobs_mod, "llmobs_capture_content_enabled", return_value=True),
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=tool_call_stream(),
            messages=[{"role": "user", "content": "use tools"}],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            llmobs_span=llmobs_handle,
        )
        async for _ in wrapped:
            pass

    tool_calls = captured_output[-1][0]["tool_calls"]
    assert [tool_call["name"] for tool_call in tool_calls] == ["second", "tenth"]


@pytest.mark.asyncio
async def test_stream_drain_measures_the_tail_after_the_last_content_chunk():
    """The drain is the gap between the model's last content and the stream ending.

    A stream is not finished when the answer is: providers send a final chunk,
    and usually a usage chunk, after the last content. Without this span that
    tail is invisible inside ``provider_stream_duration`` — a real trace showed
    766ms of stream around 153ms of text with no way to tell whether the model
    was still working or the stream was just being drained.

    The gaps here are deliberate and asymmetric: 120ms between the two content
    chunks and 250ms after the last one. A drain measured from the *first*
    content chunk, or from "now" at the end, would not report ~250ms.
    """

    async def paced_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="Hel", reasoning_content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            model="openai/gpt-5.4",
        )
        await asyncio.sleep(0.12)
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="lo", reasoning_content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            model="openai/gpt-5.4",
        )
        # The provider keeps the stream open after the answer is complete.
        await asyncio.sleep(0.25)
        yield SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
            model="openai/gpt-5.4",
        )

    service = LiteLLMService()
    service.enable_cost_tracking = False
    response_metadata: dict[str, Any] = {}

    with (
        patch.object(litellm_service, "_record_llm_usage_event", new=_async_noop),
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=paced_stream(),
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            reasoning_fields={"reasoning_mode": "effort", "reasoning_effort": "low", "reasoning_budget_tokens": None},
            response_metadata=response_metadata,
            tenant_id="tenant-a",
            service_tier="default",
            llmobs_operation="responses_api",
        )
        [_ async for _ in wrapped]

    spans = {s["name"]: s for s in response_metadata["_trace_diagnostics"]["stream_model_response"]["spans"]}
    tail_ms = spans["post_answer_generation"]["duration_ms"]
    stream_ms = spans["provider_stream_duration"]["duration_ms"]

    # ~250ms of tail, not the ~370ms it would report if measured from the first
    # content chunk, and not ~0ms if measured from the end of the stream. On
    # this path every provider chunk is an adapted chunk, so the drain proper
    # is whatever is left after the provider went quiet.
    assert 200 <= tail_ms < 340, f"post-answer tail was {tail_ms}ms"
    assert tail_ms < stream_ms


@pytest.mark.asyncio
async def test_post_answer_generation_starts_at_visible_text_before_tool_arguments():
    """Tool-call deltas after visible text must remain in post-answer generation."""

    async def paced_tool_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="Answer", reasoning_content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            model="openai/gpt-5.4",
        )
        await asyncio.sleep(0.1)
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning_content="thinking",
                        tool_calls=[SimpleNamespace(function=SimpleNamespace(arguments='{"query":"x"}'))],
                    ),
                    finish_reason=None,
                )
            ],
            model="openai/gpt-5.4",
        )
        await asyncio.sleep(0.1)
        yield SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
            model="openai/gpt-5.4",
        )

    service = LiteLLMService()
    service.enable_cost_tracking = False
    response_metadata: dict[str, Any] = {}

    with (
        patch.object(litellm_service, "_record_llm_usage_event", new=_async_noop),
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=paced_tool_stream(),
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            response_metadata=response_metadata,
            tenant_id="tenant-a",
            service_tier="default",
        )
        [_ async for _ in wrapped]

    spans = {s["name"]: s for s in response_metadata["_trace_diagnostics"]["stream_model_response"]["spans"]}
    assert spans["post_answer_generation"]["duration_ms"] >= 180


@pytest.mark.asyncio
async def test_post_answer_generation_is_not_charged_to_our_drain():
    """A model still working after the visible answer is the provider's time, not ours.

    Observed in a real trace: a model finished its answer in 127ms and the
    stream stayed open 7.1s longer. That was function-call argument
    accumulation — the adapter consumes raw Responses events without yielding a
    chunk (see ``_ResponsesEventHeartbeat``), so no adapted chunk arrives while
    the model is very much still generating.

    Charging that to ``stream_drain`` blames our teardown for the provider's
    work. The heartbeat is what tells the two apart, so it is driven here the
    way the adapter drives it.
    """
    heartbeat = litellm_service._ResponsesEventHeartbeat()

    async def stream_with_silent_tail():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="Answer", reasoning_content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            model="openai/gpt-5.4",
        )
        # The model keeps producing — argument deltas the adapter buffers — so
        # raw events keep arriving while no adapted chunk does.
        for _ in range(6):
            await asyncio.sleep(0.04)
            heartbeat.mark_event_seen("response.function_call_arguments.delta")
        yield SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
            model="openai/gpt-5.4",
        )

    service = LiteLLMService()
    service.enable_cost_tracking = False
    response_metadata: dict[str, Any] = {}

    with (
        patch.object(litellm_service, "_record_llm_usage_event", new=_async_noop),
        patch("framework.observability.metrics.MetricsClient.get", return_value=_RecordingClient()),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=stream_with_silent_tail(),
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            reasoning_fields={"reasoning_mode": "effort", "reasoning_effort": "low", "reasoning_budget_tokens": None},
            response_metadata=response_metadata,
            tenant_id="tenant-a",
            service_tier="default",
            llmobs_operation="responses_api",
            responses_event_heartbeat=heartbeat,
        )
        [_ async for _ in wrapped]

    spans = {s["name"]: s for s in response_metadata["_trace_diagnostics"]["stream_model_response"]["spans"]}

    # ~240ms of the model still generating, and a drain that is ours and tiny.
    assert spans["post_answer_generation"]["duration_ms"] >= 180
    assert spans["stream_drain"]["duration_ms"] < 60, (
        f"drain absorbed provider generation: {spans['stream_drain']['duration_ms']}ms"
    )
