"""Tenant bootstrap's system-agent convergence against a real tenant database.

Bootstrap converges code-owned agent fields on every deploy, keeps tenant-owned
fields, leaves a tenant agent that holds a system agent's name alone (with a
warning), and refuses to start when a sub-agent names a parent that is not a
registered agent.

Real Postgres; skipped without DATABASE_URL. Each test owns a freshly migrated
tenant database because bootstrap writes and prunes the whole system catalog.
"""

from __future__ import annotations

import dataclasses
import json
import os
from unittest.mock import Mock
import uuid

import pytest
import sqlalchemy as sa

from agents import register_agent_implementations
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant
from framework.database.connection import get_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def _agent_row(db, name: str) -> sa.Row:
    async with db.async_session_factory() as session:
        return (
            await session.execute(
                sa.text(
                    "SELECT id, description, is_system_agent, extra_metadata AS metadata, retrieval_mode "
                    "FROM agents WHERE name = :name"
                ),
                {"name": name},
            )
        ).one()


@pytest.mark.usefixtures("owned_tenant")
async def test_tenant_agent_holding_a_system_agent_name_is_logged_and_left_alone(monkeypatch):
    register_agent_implementations()
    db = await get_database()
    tenant_agent_id = str(uuid.uuid4())
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "INSERT INTO agents (id, name, description, is_system_agent, is_active) "
                "VALUES (:id, 'researchagent', 'Tenant research agent', false, true)"
            ),
            {"id": tenant_agent_id},
        )
        await session.commit()
    warning = Mock(wraps=tenant_bootstrap.logger.warning)
    monkeypatch.setattr(tenant_bootstrap.logger, "warning", warning)

    await tenant_bootstrap._upsert_system_agents(db)
    await tenant_bootstrap._sync_relationships(db)

    row = await _agent_row(db, "researchagent")
    assert (row.id, row.description, row.is_system_agent) == (tenant_agent_id, "Tenant research agent", False)
    events = [call.kwargs.get("event") for call in warning.call_args_list]
    assert events.count("tenant_bootstrap.system_agent_name_taken") == 1
    assert "tenant_bootstrap.relationship_agents_absent" in events
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM agent_subagents WHERE child_id = :id"), {"id": tenant_agent_id}
            )
            == 0
        )


@pytest.mark.usefixtures("owned_tenant")
async def test_bootstrap_converges_code_owned_fields_and_keeps_tenant_owned_ones():
    register_agent_implementations()
    db = await get_database()
    await tenant_bootstrap._upsert_system_agents(db)
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE agents SET description = 'stale', retrieval_mode = 'tool_calls', "
                "extra_metadata = CAST(:metadata AS json) WHERE name = 'ResearchAgent'"
            ),
            {"metadata": json.dumps({"require_approval": True, "label": "Stale label"})},
        )
        await session.commit()

    await tenant_bootstrap._upsert_system_agents(db)

    config = AgentFactory.list_implementations()["ResearchAgent"]._agent_config
    row = await _agent_row(db, "ResearchAgent")
    assert row.description == config.description
    assert row.retrieval_mode == "tool_calls"
    assert row.metadata["require_approval"] is True
    assert row.metadata["label"] == config.label


@pytest.mark.usefixtures("owned_tenant")
async def test_sub_agent_with_an_unregistered_parent_fails_bootstrap_before_any_write(monkeypatch):
    register_agent_implementations()
    orphan = type(
        "OrphanChildAgent",
        (SubAgent,),
        {"_sub_agent_definition": dataclasses.replace(SubAgent._sub_agent_definition, parents=("NoSuchParent",))},
    )
    monkeypatch.setitem(AgentFactory._implementations, "OrphanChildAgent", orphan)
    db = await get_database()

    with pytest.raises(TenantBootstrapError) as excinfo:
        await bootstrap_tenant(db)

    assert excinfo.value.step == "code definitions"
    assert "{'OrphanChildAgent': ['NoSuchParent']}" in str(excinfo.value)
    async with db.async_session_factory() as session:
        assert await session.scalar(sa.text("SELECT count(*) FROM agents WHERE is_system_agent = true")) == 0


@pytest.mark.usefixtures("owned_tenant")
async def test_incompatible_code_model_preserves_saved_reasoning_and_blocks_all_agent_convergence(
    monkeypatch, register_model_specs
):
    """A code deployment cannot erase saved reasoning or partially converge earlier system agents."""
    from types import SimpleNamespace

    from framework.llm.model_registry import ModelSpec
    from framework.models.agent_models import AgentConfig

    nonthinking_model = "bedrock/anthropic.claude-nonthinking-fixture-v1:0"
    register_model_specs(
        {
            nonthinking_model: ModelSpec(
                "Nonthinking fixture", 128000, "bedrock", supports_tools=True, released_at="2026-01-01"
            )
        }
    )
    db = await get_database()
    first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
    saved = {"model": "openai/gpt-5.4", "reasoning": {"mode": "effort", "effort": "high"}, "include_reasoning": True}
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "INSERT INTO agents (id, name, description, is_system_agent, llm_config) VALUES "
                "(:first, 'ReasoningFirst', 'old first', true, CAST(:config AS json)), "
                "(:second, 'ReasoningSecond', 'old second', true, CAST(:config AS json))"
            ),
            {"first": first_id, "second": second_id, "config": json.dumps(saved)},
        )
        await session.commit()
    implementations = {
        "ReasoningFirst": SimpleNamespace(
            _agent_config=AgentConfig(
                name="ReasoningFirst", description="new first", llm_config={"model": "openai/gpt-5.4"}
            )
        ),
        "ReasoningSecond": SimpleNamespace(
            _agent_config=AgentConfig(
                name="ReasoningSecond",
                description="new second",
                llm_config={"model": nonthinking_model},
            )
        ),
    }
    monkeypatch.setattr(AgentFactory, "_implementations", implementations)

    with pytest.raises(ValueError, match="ReasoningSecond.*saved reasoning incompatible"):
        await tenant_bootstrap._upsert_system_agents(db)
    async with db.async_session_factory() as session:
        rows = (await session.execute(sa.text("SELECT name, description, llm_config FROM agents ORDER BY name"))).all()
    assert [(row.name, row.description, row.llm_config) for row in rows] == [
        ("ReasoningFirst", "old first", saved),
        ("ReasoningSecond", "old second", saved),
    ]

    # The operator can retain a compatible code model, then retry without editing the saved tenant choice.
    implementations["ReasoningSecond"]._agent_config = AgentConfig(
        name="ReasoningSecond", description="new second", llm_config={"model": "openai/gpt-5.4"}
    )
    assert await tenant_bootstrap._upsert_system_agents(db) == 2
    async with db.async_session_factory() as session:
        rows = (await session.execute(sa.text("SELECT name, description, llm_config FROM agents ORDER BY name"))).all()
    assert [(row.name, row.description, row.llm_config) for row in rows] == [
        ("ReasoningFirst", "new first", saved),
        ("ReasoningSecond", "new second", saved),
    ]
