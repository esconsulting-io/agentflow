"""Reasoning-only overrides and administrator model overrides survive system-agent bootstrap.

Real disposable tenant Postgres, real tenant bootstrap, and the production edit paths
(``AgentConfigurationService.update_agent``, behind ``PATCH /agents/{agent_id}``). A
second ``bootstrap_tenant`` is exactly what a server restart runs for the tenant.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from agentflow_core.agent_catalog.shared_registry import set_agent_registry
from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.database.connection import get_database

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
    agent = await AgentDefinitionStore(db).get_agent_by_name(name)
    assert agent is not None and agent.is_system_agent
    return agent


async def _bootstrapped() -> None:
    await bootstrap_tenant(await get_database())


async def test_admin_reasoning_on_system_agents_survives_bootstrap(processing_tenant: str) -> None:
    """Fails if bootstrap reverts a saved system-agent reasoning, or stops converging code-owned keys."""
    await _bootstrapped()
    main = await _agent("MainAgent")
    research = await _agent("ResearchAgent")

    await AgentConfigurationService.update_agent(main.id, {"llm_config": {"reasoning": MEDIUM}})
    await AgentConfigurationService.update_agent(research.id, {"llm_config": {"reasoning": {"mode": "disabled"}}})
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
    assert "model" not in main_config
    assert "temperature" not in main_config
    assert (await _agent("ResearchAgent")).llm_config["reasoning"] == {"mode": "disabled"}

    await AgentConfigurationService.update_agent(main.id, {"llm_config": {"reasoning": None}})
    await AgentConfigurationService.update_agent(research.id, {"llm_config": {"reasoning": None}})
    await _bootstrapped()
    assert "reasoning" not in (await _agent("MainAgent")).llm_config
    assert "reasoning" not in (await _agent("ResearchAgent")).llm_config


async def test_system_agents_keep_admin_model_config_after_bootstrap(owned_tenant: str, monkeypatch) -> None:
    from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService

    validate_model = AsyncMock()
    monkeypatch.setattr(TenantLLMService, "validate_agent_model_selection_in_session", validate_model)
    await _bootstrapped()
    main = await _agent("MainAgent")
    research = await _agent("ResearchAgent")

    await AgentConfigurationService.update_agent(
        main.id, {"llm_config": {"model": "openai/gpt-5.4-mini", "reasoning": MEDIUM}}
    )
    await AgentConfigurationService.update_agent(research.id, {"llm_config": {"temperature": 0.9}})
    await _bootstrapped()

    assert (await _agent("MainAgent")).llm_config["model"] == "openai/gpt-5.4-mini"
    assert (await _agent("MainAgent")).llm_config["reasoning"] == MEDIUM
    assert (await _agent("ResearchAgent")).llm_config["temperature"] == 0.9
