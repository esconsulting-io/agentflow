import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.cancellation import OperationCancelled
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.utils.async_tasks import drain_background_tasks


@pytest.mark.asyncio
async def test_stop_interrupts_silent_unbilled_stream_and_closes_provider():
    started = asyncio.Event()
    closed = asyncio.Event()
    token = asyncio.Event()

    async def provider():
        try:
            started.set()
            await asyncio.Event().wait()
            yield object()
        finally:
            closed.set()

    service = LiteLLMService()
    with (
        patch.object(service, "_record_stream_usage_accounting", AsyncMock()),
        patch.object(service, "_finalize_stream_observability"),
    ):
        stream = service._wrap_stream_with_metrics(
            provider(), [], "openai/gpt-5.4", ExecutionContext(call_id="silent", cancellation_token=token), True
        )
        read = asyncio.create_task(anext(stream))
        await started.wait()
        token.set()
        with pytest.raises(OperationCancelled):
            await asyncio.wait_for(read, 1)
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_kind", ["token", "task"])
@pytest.mark.parametrize(
    "model,provider_cost", [("openrouter/poolside/laguna-s-2.1", "0.0123456789"), ("openai/gpt-5.4", None)]
)
async def test_stop_returns_before_silent_receipt_without_losing_billing_or_dispatching_tools(
    cancel_kind, model, provider_cost
):
    started = asyncio.Event()
    release_receipt = asyncio.Event()
    closed = asyncio.Event()
    token = asyncio.Event()
    dispatched = []
    usage = {"prompt_tokens": 8, "completion_tokens": 2}
    if provider_cost is not None:
        usage["cost"] = provider_cost

    async def provider():
        try:
            started.set()
            await release_receipt.wait()
            # A tool decision produced after Stop must be consumed only as
            # billing evidence; it must never reach the agent consumer.
            yield SimpleNamespace(
                id="generation-cancel",
                model=model,
                usage=None,
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=None, reasoning_content=None, tool_calls=["late-tool"]),
                        finish_reason="tool_calls",
                    )
                ],
            )
            yield SimpleNamespace(id="generation-cancel", model=model, choices=[], usage=SimpleNamespace(**usage))
        finally:
            closed.set()

    service = LiteLLMService()
    accounting = AsyncMock(return_value=SimpleNamespace(input_tokens=8, output_tokens=2, total_cost=0.0123456789))
    semaphore = asyncio.BoundedSemaphore(1)
    await semaphore.acquire()
    from agentflow_core.llm.litellm_service import _ManagedStream
    from agentflow_core.llm.provider_stream import _LLMSlotStream

    slot = _LLMSlotStream(provider(), semaphore.release)
    wrapped = service._wrap_stream_with_metrics(
        slot,
        [],
        model,
        ExecutionContext(call_id="silent", cancellation_token=token),
        True,
        provider_dispatch_attempt=ProviderDispatchAttempt("dispatch-1", "tenant-123", "usage-1"),
        stream_cleanup=slot,
    )
    managed = _ManagedStream(wrapped, slot)

    async def consume():
        async for chunk in managed:
            dispatched.append(chunk)

    with (
        patch.object(service, "_record_stream_usage_accounting", accounting),
        patch.object(service, "_finalize_stream_observability"),
    ):
        task = asyncio.create_task(consume())
        await started.wait()
        if cancel_kind == "token":
            token.set()
        else:
            task.cancel()
        try:
            with pytest.raises(OperationCancelled if cancel_kind == "token" else asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert not release_receipt.is_set()
            assert not closed.is_set()
            assert semaphore.locked()
            accounting.assert_not_awaited()
            assert dispatched == []
        finally:
            release_receipt.set()
            await drain_background_tasks(timeout=2)

    assert closed.is_set()
    assert not semaphore.locked()
    assert dispatched == []
    accounting.assert_awaited_once()
    assert accounting.await_args.kwargs["provider_charge_final"] is True
    assert accounting.await_args.kwargs["last_chunk_usage"].prompt_tokens == 8
    assert accounting.await_args.kwargs["last_chunk_usage"].completion_tokens == 2


@pytest.mark.asyncio
async def test_stop_during_usage_write_finishes_run_before_accounting(monkeypatch):
    from agentflow_core.chat_runs import agent_chat_runtime
    from agentflow_core.chat_runs.agent_chat_runtime import consume_agent_chat_stream
    from agentflow_core.execution.executable import Executable
    from agentflow_core.models.executable import Event, ExecutionType

    writing_usage = asyncio.Event()
    release_usage = asyncio.Event()
    token = asyncio.Event()
    dispatched = []
    final_states = []
    service = LiteLLMService()

    async def provider():
        yield SimpleNamespace(
            id="generation",
            model="openai/gpt-5.4",
            choices=[],
            usage=SimpleNamespace(prompt_tokens=8, completion_tokens=2),
        )

    async def write_usage(**kwargs):
        writing_usage.set()
        await release_usage.wait()
        return SimpleNamespace(input_tokens=8, output_tokens=2, total_cost=0.01)

    class ChatTurn(Executable):
        _role = ExecutionType.AGENT

        async def _do(self, input, context, **kwargs):
            async for _ in service._wrap_stream_with_metrics(
                provider(),
                [],
                "openai/gpt-5.4",
                context,
                True,
                provider_dispatch_attempt=ProviderDispatchAttempt("dispatch-1", "tenant-123", "usage-1"),
            ):
                pass
            dispatched.append("next-tool")
            yield Event.delta(call_id=context.call_id, content="Finished")

    async def finish_run(**kwargs):
        final_states.append(kwargs["status"])

    sink = SimpleNamespace(publish=AsyncMock(), finish=AsyncMock())
    monkeypatch.setattr(service, "_record_stream_usage_accounting", write_usage)
    monkeypatch.setattr(service, "_finalize_stream_observability", lambda **_kwargs: None)
    turn = ChatTurn(name="CancellationTest")
    monkeypatch.setattr(agent_chat_runtime, "settle_conversation_run", finish_run)
    monkeypatch.setattr(agent_chat_runtime, "record_conversation_run_event_markers", AsyncMock())
    task = asyncio.create_task(
        consume_agent_chat_stream(
            event_generator=turn.run("go", call_id="root", cancellation_token=token),
            sink=sink,
            conversation_id="conv",
            user_id=None,
            tenant_name="contoso",
            agent_id=None,
            root_call_id="root",
            lock_lease=None,
            conversation_run_id=None,
            schedule_memory=False,
        )
    )
    await asyncio.wait_for(writing_usage.wait(), 2)
    token.set()
    try:
        result = await asyncio.wait_for(task, 1)
        assert result.status == "cancelled"
        assert final_states == ["cancelled"]
        assert dispatched == []
        sink.finish.assert_awaited_once()
        assert not release_usage.is_set()
    finally:
        release_usage.set()
        await drain_background_tasks(timeout=2)


@pytest.mark.asyncio
async def test_paid_early_close_bounds_receipt_drain_and_preserves_partial_usage_without_dispatch(monkeypatch):
    entered_drain = asyncio.Event()
    closed = asyncio.Event()
    partial_usage = SimpleNamespace(prompt_tokens=8, completion_tokens=2)

    async def provider():
        try:
            yield SimpleNamespace(choices=[], usage=partial_usage, model="openai/gpt-5.4")
            entered_drain.set()
            while True:
                # Continuous provider activity must not renew the total deadline.
                await asyncio.sleep(0)
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content=None, reasoning_content=None, tool_calls=["late-tool"]),
                            finish_reason=None,
                        )
                    ],
                    usage=None,
                )
        finally:
            closed.set()

    service = LiteLLMService()
    accounting = AsyncMock(return_value=SimpleNamespace(input_tokens=8, output_tokens=2, total_cost=0.01))
    metadata = {}
    monkeypatch.setattr("agentflow_core.config.settings.LLM_STREAM_TERMINAL_RECEIPT_TIMEOUT", 0.01)
    monkeypatch.setattr(service, "_record_stream_usage_accounting", accounting)
    monkeypatch.setattr(service, "_finalize_stream_observability", lambda **_kwargs: None)
    stream = service._wrap_stream_with_metrics(
        provider(),
        [],
        "openai/gpt-5.4",
        ExecutionContext(call_id="bounded-drain"),
        True,
        response_metadata=metadata,
        provider_dispatch_attempt=ProviderDispatchAttempt("dispatch-bounded", "tenant-123", "usage-bounded"),
    )
    first = await anext(stream)
    assert first.usage is partial_usage
    await asyncio.wait_for(stream.aclose(), 2)
    assert entered_drain.is_set()
    assert closed.is_set()
    accounting.assert_awaited_once()
    assert accounting.await_args.kwargs["last_chunk_usage"] is partial_usage
    assert accounting.await_args.kwargs["provider_charge_final"] is False
    assert accounting.await_args.kwargs["completed"] is False
    assert accounting.await_args.kwargs["stream_error_type"] == "TerminalReceiptDrainTimeout"
    assert metadata["_terminal_receipt_drain_timed_out"] is True
