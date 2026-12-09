"""Prompt-cache pre-warm claims in real Redis (``POST /agents/{id}/prewarm``).

The SPA warms once per agent and conversation, so a new chat warms twice and
every opened conversation warms again. A warm whose exact prefix a recent warm
already cached must not bill that prefix again, and a warm of any other prefix
must still be sent.
"""

from __future__ import annotations

import uuid

import pytest

from app.agent_start_service import prewarm_agent_cache
from config import settings as config_settings
from framework.budget.providers import tenant_budget_context
from framework.context.tool_context import set_tenant_context
from framework.utils import redis_pool
from tests.fixtures.prerequisites import require_session_redis_url
from tests.unit.endpoints.test_prewarm_cache import _drain_background_warm, _FakeAgent, _patch_prewarm_dependencies
from tests.utils.principal_fakes import principal_namespace

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def shared_redis(monkeypatch: pytest.MonkeyPatch):
    redis_url = require_session_redis_url("the prewarm cache is shared through a real Redis")
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setattr(config_settings, "REDIS_URL", redis_url)
    await redis_pool.close_shared_redis()
    client = await redis_pool.get_shared_redis()
    run = uuid.uuid4().hex
    try:
        yield run
    finally:
        keys = [key async for key in client.scan_iter(match=f"agentflow_prompt_cache_prewarm:*{run}*")]
        if keys:
            await client.delete(*keys)
        await redis_pool.close_shared_redis()


async def _warm(tenant_id: str) -> dict:
    set_tenant_context(tenant_id)
    user = principal_namespace(
        tenant_name=tenant_id,
        user_id="user-1",
        runtime_budget_context=tenant_budget_context(tenant_id),
    )
    result = await prewarm_agent_cache(id="agent-db-id", current_user=user, credentials=None)
    await _drain_background_warm()
    return result


async def test_a_repeat_warm_of_the_same_prefix_sends_no_provider_request(
    monkeypatch: pytest.MonkeyPatch, shared_redis: str
) -> None:
    agent = _FakeAgent("anthropic/claude-opus-4-8")
    _patch_prewarm_dependencies(monkeypatch, agent)

    first = await _warm(f"tenant-{shared_redis}")
    second = await _warm(f"tenant-{shared_redis}")

    assert first == {"status": "scheduled", "model": "anthropic/claude-opus-4-8"}
    assert second == {"status": "warm", "model": "anthropic/claude-opus-4-8"}
    assert len(agent.llm_service.chat_kwargs) == 1


async def test_another_tenant_or_a_changed_prefix_still_warms(
    monkeypatch: pytest.MonkeyPatch, shared_redis: str
) -> None:
    agent = _FakeAgent("openai/gpt-5.4")
    _patch_prewarm_dependencies(monkeypatch, agent)
    await _warm(f"tenant-a-{shared_redis}")

    other_tenant = await _warm(f"tenant-b-{shared_redis}")
    monkeypatch.setattr(
        agent,
        "_resolve_selected_tool_definitions",
        lambda _selected_tools, *, request_context: [  # noqa: ARG005 - matches the agent method signature
            {"type": "function", "function": {"name": "do_other_thing"}}
        ],
    )
    changed_prefix = await _warm(f"tenant-a-{shared_redis}")

    assert other_tenant["status"] == "scheduled"
    assert changed_prefix["status"] == "scheduled"
    assert len(agent.llm_service.response_kwargs) == 3


async def test_a_changed_agent_reasoning_warms_again(monkeypatch: pytest.MonkeyPatch, shared_redis: str) -> None:
    """Adaptive-thinking caches are keyed on effort, so a claim for one effort must not stand in for another."""
    agent = _FakeAgent("anthropic/claude-opus-4-8")
    _patch_prewarm_dependencies(monkeypatch, agent)
    await _warm(f"tenant-{shared_redis}")

    agent.config.llm_config["reasoning"] = {"mode": "effort", "effort": "high"}
    changed_reasoning = await _warm(f"tenant-{shared_redis}")

    assert changed_reasoning["status"] == "scheduled"
    assert len(agent.llm_service.chat_kwargs) == 2
