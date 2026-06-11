"""Agent-instance max_tokens resolution in Agent.chat().

Precedence: per-call override > agent ``llm_config["max_tokens"]`` > None
(no cap parameter sent; the provider default applies).
"""

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.models.executable import ExecutionContext
from tests.utils.mock_services import MockLLMService

pytestmark = pytest.mark.unit


class _RecordingLLMService(MockLLMService):
    """MockLLMService that records the kwargs of every create_response call."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.create_response_calls: list[dict] = []

    async def create_response(self, *args, **kwargs):
        self.create_response_calls.append(kwargs)
        return await super().create_response(*args, **kwargs)


async def _run_chat(agent: Agent, **chat_kwargs) -> None:
    context = ExecutionContext(call_id="call_1", root_call_id="call_1")
    async for _ in agent.chat(messages=[{"role": "user", "content": "hi"}], context=context, **chat_kwargs):
        pass


@pytest.mark.asyncio
async def test_agent_llm_config_max_tokens_reaches_request():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="CappedAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.2, "max_tokens": 2048},
    )

    await _run_chat(agent)

    assert service.create_response_calls[0]["max_tokens"] == 2048


@pytest.mark.asyncio
async def test_per_call_max_tokens_overrides_agent_config():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="CappedAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.2, "max_tokens": 2048},
    )

    await _run_chat(agent, max_tokens=512)

    assert service.create_response_calls[0]["max_tokens"] == 512


@pytest.mark.asyncio
async def test_no_max_tokens_anywhere_sends_no_cap():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(name="UncappedAgent", llm_service=service)

    assert "max_tokens" not in agent.config.llm_config
    await _run_chat(agent)

    assert service.create_response_calls[0]["max_tokens"] is None


@pytest.mark.asyncio
async def test_sub_agent_llm_config_max_tokens_reaches_request():
    service = _RecordingLLMService(responses=["ok"])
    sub_agent = SubAgent(
        name="CappedSubAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.0, "max_tokens": 4096},
    )

    await _run_chat(sub_agent)

    assert service.create_response_calls[0]["max_tokens"] == 4096
