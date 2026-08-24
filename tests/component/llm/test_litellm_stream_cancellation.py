import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.cancellation import OperationCancelled
from framework.llm.litellm_service import LiteLLMService, _await_stream_chunk_without_cancelling_provider
from framework.models.executable import ExecutionContext


@pytest.mark.asyncio
async def test_wrap_stream_with_metrics_preserves_operation_cancelled():
    service = LiteLLMService()
    token = asyncio.Event()
    token.set()
    context = ExecutionContext(call_id="agent_cancel_test", cancellation_token=token)

    async def stream_generator():
        # One chunk is enough; cancellation is checked per chunk iteration.
        yield object()

    wrapped = service._wrap_stream_with_metrics(
        stream_generator=stream_generator(),
        messages=[],
        model="openai/gpt-5.4",
        context=context,
        stream=True,
    )

    with pytest.raises(OperationCancelled):
        async for _ in wrapped:
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "provider_cost"),
    [
        ("openrouter/poolside/laguna-s-2.1", "0.0123456789"),
        ("openai/gpt-5.4", None),
    ],
)
async def test_task_cancellation_does_not_interrupt_terminal_billing_read(model, provider_cost):
    terminal_read_started = asyncio.Event()
    release_terminal_receipt = asyncio.Event()
    provider_read_interrupted = False

    async def stream_generator():
        nonlocal provider_read_interrupted
        yield SimpleNamespace(
            id="generation-cancel",
            model=model,
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="visible", reasoning_content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        )
        terminal_read_started.set()
        try:
            await release_terminal_receipt.wait()
        except asyncio.CancelledError:
            provider_read_interrupted = True
            raise
        terminal_usage = {"prompt_tokens": 8, "completion_tokens": 2}
        if provider_cost is not None:
            terminal_usage["cost"] = provider_cost
        yield SimpleNamespace(
            id="generation-cancel",
            model=model,
            choices=[],
            usage=SimpleNamespace(**terminal_usage),
        )

    service = LiteLLMService()
    accounting = AsyncMock(return_value=SimpleNamespace(input_tokens=8, output_tokens=2, total_cost=0.0123456789))
    with (
        patch.object(service, "_record_stream_usage_accounting", accounting),
        patch.object(service, "_finalize_stream_observability"),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=stream_generator(),
            messages=[],
            model=model,
            context=None,
            stream=True,
            provider_dispatch_attempt=SimpleNamespace(),
        )
        first_chunk = await wrapped.__anext__()
        cancelled_read = asyncio.create_task(wrapped.__anext__())
        await terminal_read_started.wait()
        cancelled_read.cancel()
        await asyncio.sleep(0)
        release_terminal_receipt.set()

        with pytest.raises(asyncio.CancelledError):
            await cancelled_read

    assert first_chunk.choices[0].delta.content == "visible"
    assert provider_read_interrupted is False
    assert accounting.await_args.kwargs["provider_charge_final"] is True


@pytest.mark.asyncio
async def test_task_cancellation_is_preserved_when_terminal_read_exhausts_stream():
    terminal_read_started = asyncio.Event()
    finish_stream = asyncio.Event()

    async def exhausted_stream():
        terminal_read_started.set()
        await finish_stream.wait()
        if False:
            yield None

    iterator = exhausted_stream().__aiter__()
    read = asyncio.create_task(
        _await_stream_chunk_without_cancelling_provider(
            iterator,
            model="openai/gpt-5.4",
            timeout=1,
            stage="terminal_receipt",
            responses_event_heartbeat=None,
        )
    )
    await terminal_read_started.wait()
    read.cancel()
    await asyncio.sleep(0)
    finish_stream.set()

    with pytest.raises(asyncio.CancelledError):
        await read
