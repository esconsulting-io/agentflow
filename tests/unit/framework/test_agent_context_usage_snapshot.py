import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentflow_core import context_usage
from agentflow_core.agents.agent import Agent
from agentflow_core.llm import context_snapshot
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.utils.service_registry import ServiceRegistry
from tests.fixtures.agent_chat import model_turn_inputs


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

    monkeypatch.setattr(context_snapshot, "get_model_context_window", lambda _model: 128_000)
    agent = Agent(name="SnapshotAgent", llm_config={"model": "openai/gpt-5.4-mini"})

    with patch("agentflow_core.llm.usage_helpers.count_local_tokens", side_effect=_token_counter):
        payload = None
        async for _event, turn_payload in agent.chat(
            **model_turn_inputs(
                agent, messages=messages, context=context, tools=tools, context_usage_snapshot_tasks=snapshot_tasks
            )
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
