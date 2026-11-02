import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from framework import context_usage
from framework.agents.agent import Agent
from framework.models.executable import ExecutionContext
from framework.services import ServiceRegistry

pytestmark = [pytest.mark.unit]


class _StreamOpeningLLMService:
    def __init__(self) -> None:
        self.opened = False

    async def create_response(self, **_kwargs):
        self.opened = True

        async def _stream():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="hello"),
                        finish_reason=None,
                    )
                ]
            )
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(),
                        finish_reason="stop",
                    )
                ]
            )

        return _stream()


@pytest.fixture(autouse=True)
def _services():
    ServiceRegistry.clear()
    llm_service = _StreamOpeningLLMService()
    ServiceRegistry.register("llm_service", llm_service)
    yield llm_service
    ServiceRegistry.clear()


@pytest.mark.asyncio
async def test_context_usage_snapshot_counts_tokens_after_stream_open_off_loop(_services, monkeypatch):
    main_thread_id = threading.get_ident()
    token_counter_threads: list[int] = []
    snapshot_tasks: list[asyncio.Task] = []
    context = ExecutionContext(call_id="call_1", persist_trace_phases=True)
    messages = [{"role": "user", "content": "count this message"}]
    tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]

    def _token_counter(*, model: str, text: str) -> int:  # noqa: ARG001
        assert _services.opened
        thread_id = threading.get_ident()
        token_counter_threads.append(thread_id)
        assert thread_id != main_thread_id
        return max(len(text.split()), 1)

    monkeypatch.setattr(context_usage, "_model_context_window", lambda _model: 128_000)
    agent = Agent(name="SnapshotAgent", llm_config={"model": "openai/gpt-5.4-mini"})

    with patch("framework.llm.litellm_service._litellm_token_counter", side_effect=_token_counter):
        payload = None
        async for _event, turn_payload in agent.chat(
            messages=messages,
            context=context,
            tools=tools,
            context_usage_snapshot_tasks=snapshot_tasks,
        ):
            if turn_payload is not None:
                payload = turn_payload

        assert payload is not None
        assert payload.final_response == "hello"
        assert _services.opened
        assert snapshot_tasks
        assert not token_counter_threads or all(thread_id != main_thread_id for thread_id in token_counter_threads)

        run_state = SimpleNamespace(context_usage_snapshot_tasks=snapshot_tasks)
        await Agent._drain_context_usage_snapshot_tasks(context, run_state)

    assert token_counter_threads
    metrics = context.get_custom_metrics()
    assert metrics[context_usage.CONTEXT_USAGE_SUMMARY_METRIC_KEY]["version"] == 1
    assert metrics[context_usage.CONTEXT_USAGE_DETAIL_METRIC_KEY]["categories"]


@pytest.mark.asyncio
async def test_context_usage_snapshot_is_not_scheduled_without_debug_capture(_services):
    context = ExecutionContext(call_id="call_without_debug")
    snapshot_tasks: list[asyncio.Task] = []
    agent = Agent(name="SnapshotAgent", llm_config={"model": "openai/gpt-5.4-mini"})

    async for _event, _turn_payload in agent.chat(
        messages=[{"role": "user", "content": "do not capture this"}],
        context=context,
        tools=[],
        context_usage_snapshot_tasks=snapshot_tasks,
    ):
        pass

    assert snapshot_tasks == []
    assert context_usage.CONTEXT_USAGE_SUMMARY_METRIC_KEY not in context.get_custom_metrics()
    assert context_usage.CONTEXT_USAGE_DETAIL_METRIC_KEY not in context.get_custom_metrics()
