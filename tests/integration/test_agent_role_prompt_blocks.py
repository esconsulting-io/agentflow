"""Registered prompt blocks join the default composition of the agents they declare.

A registered block that declares ``agents=[...]`` (``research_role`` and the
other ``*_role`` blocks, MainAgent's ``company_context``) belongs to that
agent's default prompt, and a shared row that retargets the block moves it.
A static block with an empty ``agents=`` list (``soul``, ``role``,
``constitution``, ``action_guidance``, ``ui_core``) is global and belongs to
every agent's default prompt; its ``direct_only`` frontmatter keeps it out of
DELEGATED renders. These tests bootstrap a disposable, freshly migrated tenant
and render each system agent's real system prompt from its persisted
``prompt_configs`` row, then prove that bootstrap converges an existing
tenant's ``system_default`` configs while leaving customized configs alone.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

import pytest
import sqlalchemy as sa

from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.database.connection import get_database
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.prompts.db_blocks import load_db_prompt_blocks
from agentflow_core.prompts.prompt_config_service import get_prompt_config_service
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("bootstrapped_tenant")]

AGENT_ROLE_BLOCKS = {
    "ResearchAgent": "research_role",
    "SlackAgent": "slack_role",
    "ResourceAuthorAgent": "resource_author_role",
    "DefaultSubAgent": "default_sub_agent_role",
    "ModelCouncilAgent": "model_council_role",
}
GLOBAL_DIRECT_ONLY_BLOCKS = ("soul", "role", "constitution", "action_guidance", "ui_core")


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
                "revision = prompt_configs.revision + 1 FROM agents WHERE agents.id = prompt_configs.agent_id "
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
        await load_db_prompt_blocks(None, include_unavailable=True, include_all_dynamic_overrides=False)
    )
    request_context = RuntimeContext(memory_enabled=True, agent_invocation_mode=mode, prompt_configs=prompt_configs)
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
    assert role_block in block_ids
    if mode is AgentInvocationMode.DELEGATED:
        assert prompt.startswith(f"<{role_block}>")
    else:
        assert prompt.startswith("<soul>")
        assert f"<{role_block}>" in prompt
    for other_role_block in set(AGENT_ROLE_BLOCKS.values()) - {role_block}:
        assert f"<{other_role_block}>" not in prompt


async def test_fresh_tenant_renders_global_blocks_at_direct_position_only() -> None:
    await _bootstrap()

    configuration_source, main_block_ids = await _tenant_prompt_config("MainAgent")
    main_direct = await _render_system_prompt("MainAgent", AgentInvocationMode.DIRECT)
    main_delegated = await _render_system_prompt("MainAgent", AgentInvocationMode.DELEGATED)
    research_delegated = await _render_system_prompt("ResearchAgent", AgentInvocationMode.DELEGATED)

    assert configuration_source == "system_default"
    assert "error_handling" not in main_block_ids
    for block_id in GLOBAL_DIRECT_ONLY_BLOCKS:
        assert block_id in main_block_ids
        assert f"<{block_id}>" in main_direct
        assert f"<{block_id}>" not in main_delegated
        assert f"<{block_id}>" not in research_delegated
    for role_block in AGENT_ROLE_BLOCKS.values():
        assert role_block not in main_block_ids
        assert f"<{role_block}>" not in main_direct


async def test_fresh_tenant_assigns_company_context_to_main_agent_only() -> None:
    await _bootstrap()

    _, main_block_ids = await _tenant_prompt_config("MainAgent")
    assert "company_context" in main_block_ids
    for agent_name in AGENT_ROLE_BLOCKS:
        _, block_ids = await _tenant_prompt_config(agent_name)
        assert "company_context" not in block_ids


async def test_shared_row_retarget_moves_an_agent_targeted_block_into_defaults() -> None:
    await _bootstrap()
    db = await get_database()
    retarget = await PromptStore(db).create_prompt_block(
        name="company_context",
        description="Company context retargeted to ResearchAgent",
        message="system",
        block_type="dynamic",
        mode="cached",
        scope="conversation",
        tags=[],
        order=None,
        ttl=1800,
        agents=["ResearchAgent"],
        body=None,
        available=True,
        created_by_user_id=None,
    )
    try:
        await _bootstrap()

        _, research_block_ids = await _tenant_prompt_config("ResearchAgent")
        _, slack_block_ids = await _tenant_prompt_config("SlackAgent")
        assert "company_context" in research_block_ids
        assert "company_context" not in slack_block_ids
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM prompt_blocks WHERE id = :id"), {"id": retarget.id})
            await session.commit()
        await _bootstrap()

    _, research_block_ids = await _tenant_prompt_config("ResearchAgent")
    assert "company_context" not in research_block_ids


async def test_bootstrap_converges_existing_defaults_and_keeps_customized_configs() -> None:
    await _bootstrap()
    _, research_block_ids = await _tenant_prompt_config("ResearchAgent")
    _, slack_block_ids = await _tenant_prompt_config("SlackAgent")
    # A stale system_default composition that predates the agent's role block.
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
