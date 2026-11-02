"""Reasoning is tenant-owned on system agents; every other ``llm_config`` key stays code-owned.

Real disposable tenant Postgres, real tenant bootstrap, and the production edit paths
(``PATCH /agent/{id}/config`` handler and ``SubAgentService.update_sub_agent``). A
second ``bootstrap_tenant`` is exactly what a server restart runs for the tenant.
"""

from __future__ import annotations

from fastapi import HTTPException
import pytest
import sqlalchemy as sa

from app.endpoints.management import _apply_agent_config_updates
from app.endpoints.shared import AgentConfigUpdate
from config.settings import DEFAULT_AGENT_LLM_CONFIG
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.shared_registry import set_agent_registry
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_database
from framework.services.subagent_service import SubAgentService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MEDIUM = {"mode": "effort", "effort": "medium"}


@pytest.fixture(autouse=True)
def _agent_registry():
    set_agent_registry(DatabaseBackedRegistry(cache_enabled=False))
    try:
        yield
    finally:
        set_agent_registry(None)


async def _agent(name: str):
    db = await get_database()
    agent = await db.get_agent_by_name(name)
    assert agent is not None and agent.is_system_agent
    return agent


async def _bootstrapped() -> None:
    result = await bootstrap_tenant(await get_database())
    assert not result.errors, result.errors


async def test_admin_reasoning_on_system_agents_survives_bootstrap(processing_tenant: str) -> None:
    """Fails if bootstrap reverts a saved system-agent reasoning, or stops converging code-owned keys."""
    await _bootstrapped()
    main = await _agent("MainAgent")
    research = await _agent("ResearchAgent")

    await _apply_agent_config_updates(main.id, AgentConfigUpdate(llm_config={"reasoning": MEDIUM}))
    await SubAgentService.update_sub_agent(research.id, {"llm_config": {"reasoning": {"mode": "disabled"}}})
    db = await get_database()
    async with db.async_session_factory() as session:
        # Drift a code-owned key the way a stale deploy would leave it.
        await session.execute(
            sa.text(
                "UPDATE agents SET llm_config = (llm_config::jsonb || '{\"temperature\": 0.3}'::jsonb)::json "
                "WHERE name = 'MainAgent'"
            )
        )
        await session.commit()

    await _bootstrapped()

    main_config = (await _agent("MainAgent")).llm_config
    assert main_config["reasoning"] == MEDIUM
    assert main_config["model"] == DEFAULT_AGENT_LLM_CONFIG["model"]
    assert main_config["temperature"] == DEFAULT_AGENT_LLM_CONFIG["temperature"]
    assert (await _agent("ResearchAgent")).llm_config["reasoning"] == {"mode": "disabled"}

    await _apply_agent_config_updates(main.id, AgentConfigUpdate(llm_config={"reasoning": None}))
    await SubAgentService.update_sub_agent(research.id, {"llm_config": {"reasoning": None}})
    await _bootstrapped()
    assert "reasoning" not in (await _agent("MainAgent")).llm_config
    assert "reasoning" not in (await _agent("ResearchAgent")).llm_config


async def test_system_agents_reject_code_owned_llm_config_edits(processing_tenant: str) -> None:
    """Fails if a system agent accepts a model/temperature edit that bootstrap would silently revert."""
    await _bootstrapped()
    main = await _agent("MainAgent")
    research = await _agent("ResearchAgent")

    with pytest.raises(HTTPException) as main_rejection:
        await _apply_agent_config_updates(
            main.id,
            AgentConfigUpdate(llm_config={"model": "openai/gpt-5.4-mini", "reasoning": MEDIUM}),
        )
    assert main_rejection.value.status_code == 403
    assert "code-owned keys cannot be edited: model" in main_rejection.value.detail

    with pytest.raises(PermissionError, match="code-owned keys cannot be edited: temperature"):
        await SubAgentService.update_sub_agent(research.id, {"llm_config": {"temperature": 0.9}})

    # Echoing the whole stored config back with only reasoning changed is a reasoning edit.
    await _apply_agent_config_updates(
        main.id,
        AgentConfigUpdate(llm_config={**main.llm_config, "reasoning": MEDIUM}),
    )
    assert (await _agent("MainAgent")).llm_config["reasoning"] == MEDIUM
    await _apply_agent_config_updates(main.id, AgentConfigUpdate(llm_config={"reasoning": None}))
