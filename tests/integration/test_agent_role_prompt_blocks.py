"""Agent-targeted prompt blocks join each agent's default composition.

A registered block that declares ``agents=[...]`` (``research_role`` and the
other ``*_role`` blocks, MainAgent's ``company_context``) belongs to that
agent's default prompt. These tests bootstrap a disposable, freshly migrated
tenant and render each system agent's real system prompt from its persisted
``prompt_configs`` row, then prove that bootstrap converges an existing
tenant's ``system_default`` configs while leaving customized configs alone.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

import pytest
import sqlalchemy as sa

from framework.agents.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_database
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.prompts.db_blocks import load_db_prompt_blocks
from framework.services.prompt_config_service import get_prompt_config_service
from scripts.sync_system_catalog import register_runtime_catalog_modules

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]

AGENT_ROLE_BLOCKS = {
    "ResearchAgent": "research_role",
    "SlackAgent": "slack_role",
    "ArtifactAuthorAgent": "artifact_author_role",
    "DefaultSubAgent": "default_sub_agent_role",
    "ModelCouncilAgent": "model_council_role",
}


async def _bootstrap() -> None:
    register_runtime_catalog_modules()
    await bootstrap_tenant(await get_database())


async def _tenant_prompt_config(agent_name: str) -> tuple[str, list[str]]:
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                sa.text(
                    "SELECT prompt_configs.configuration_source, prompt_configs.block_ids FROM prompt_configs "
                    "JOIN agents ON agents.id = prompt_configs.agent_id "
                    "WHERE agents.name = :name AND prompt_configs.user_id IS NULL"
                ),
                {"name": agent_name},
            )
        ).one()
    return row.configuration_source, list(row.block_ids)


async def _set_tenant_prompt_config(agent_name: str, *, configuration_source: str, block_ids: list[str]) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE prompt_configs SET configuration_source = :source, block_ids = CAST(:block_ids AS jsonb), "
                "revision = revision + 1 FROM agents WHERE agents.id = prompt_configs.agent_id "
                "AND agents.name = :name AND prompt_configs.user_id IS NULL"
            ),
            {"source": configuration_source, "block_ids": json.dumps(block_ids), "name": agent_name},
        )
        await session.commit()


async def _render_system_prompt(agent_name: str, mode: AgentInvocationMode) -> str:
    agent = await DatabaseBackedRegistry(cache_enabled=False).get_agent_by_name(agent_name, use_cache=False)
    assert agent is not None
    prompt_configs = await (await get_prompt_config_service()).list_effective_prompt_configs()
    db_prompt_block_rows: list[Mapping[str, Any]] = list(
        await load_db_prompt_blocks(None, include_disabled=True, include_all_dynamic_overrides=False)
    )
    request_context = RuntimeContext(agent_invocation_mode=mode, prompt_configs=prompt_configs)
    request_context.set_db_prompt_block_rows(db_prompt_block_rows)
    return agent._build_system_messages(request_context=request_context)[0]["content"]


@pytest.mark.parametrize("mode", [AgentInvocationMode.DIRECT, AgentInvocationMode.DELEGATED])
@pytest.mark.parametrize(("agent_name", "role_block"), sorted(AGENT_ROLE_BLOCKS.items()))
async def test_fresh_tenant_renders_each_agent_role_block(
    agent_name: str, role_block: str, mode: AgentInvocationMode
) -> None:
    await _bootstrap()

    configuration_source, block_ids = await _tenant_prompt_config(agent_name)
    prompt = await _render_system_prompt(agent_name, mode)

    assert configuration_source == "system_default"
    assert block_ids[0] == role_block
    assert prompt.startswith(f"<{role_block}>")
    for other_role_block in set(AGENT_ROLE_BLOCKS.values()) - {role_block}:
        assert f"<{other_role_block}>" not in prompt


async def test_fresh_tenant_assigns_company_context_to_main_agent_only() -> None:
    await _bootstrap()

    _, main_block_ids = await _tenant_prompt_config("MainAgent")
    assert "company_context" in main_block_ids
    for agent_name in AGENT_ROLE_BLOCKS:
        _, block_ids = await _tenant_prompt_config(agent_name)
        assert "company_context" not in block_ids


async def test_bootstrap_converges_existing_defaults_and_keeps_customized_configs() -> None:
    await _bootstrap()
    _, research_block_ids = await _tenant_prompt_config("ResearchAgent")
    _, slack_block_ids = await _tenant_prompt_config("SlackAgent")
    # The composition every system agent was seeded with before agent-targeted
    # blocks joined the defaults.
    pre_fix_block_ids = [block_id for block_id in research_block_ids if block_id != "research_role"]
    customized_block_ids = ["execution_protocol", "communication", "citations"]
    await _set_tenant_prompt_config("ResearchAgent", configuration_source="system_default", block_ids=pre_fix_block_ids)
    await _set_tenant_prompt_config("SlackAgent", configuration_source="tenant_custom", block_ids=customized_block_ids)
    try:
        assert await _tenant_prompt_config("ResearchAgent") == ("system_default", pre_fix_block_ids)

        await _bootstrap()

        assert await _tenant_prompt_config("ResearchAgent") == ("system_default", research_block_ids)
        assert "<research_role>" in await _render_system_prompt("ResearchAgent", AgentInvocationMode.DELEGATED)
        assert await _tenant_prompt_config("SlackAgent") == ("tenant_custom", customized_block_ids)
        assert "<slack_role>" not in await _render_system_prompt("SlackAgent", AgentInvocationMode.DELEGATED)
    finally:
        await _set_tenant_prompt_config("SlackAgent", configuration_source="system_default", block_ids=slack_block_ids)
        await _bootstrap()
