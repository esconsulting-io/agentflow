"""Tenant bootstrap's system-agent convergence against a real tenant database.

Bootstrap converges code-owned agent fields on every deploy, keeps tenant-owned
fields, leaves a tenant agent that holds a system agent's name alone (with a
warning), and refuses to start when a sub-agent names a parent that is not a
registered agent.

Real Postgres; skipped without DATABASE_URL. Each test owns a freshly migrated
tenant database because bootstrap writes and prunes the whole system catalog.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest
import sqlalchemy as sa

from agents import register_agent_implementations
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant
from framework.database.catalog_locks import acquire_locks, agent_lock_key
from framework.database.connection import get_database
from framework.models.agent_models import SYSTEM_AGENT_OVERRIDDEN_FIELDS, AgentConfig

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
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
                "INSERT INTO agents (id, name, description, is_system_agent, archived_at) VALUES (:id, "
                "'researchagent', 'Tenant research agent', false, NULL)"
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
async def test_drifted_system_agents_are_repaired_with_the_same_queries_for_any_number_of_agents(monkeypatch):
    """A drifted, an archived and a deleted system agent converge; current ones are not written."""
    db = await get_database()
    statements: list[str] = []

    async def converge(count: int) -> int:
        implementations = {
            name: SimpleNamespace(_agent_config=AgentConfig(name=name, description=f"{name} from code"))
            for name in (f"Batch{index}" for index in range(count))
        }
        monkeypatch.setattr(AgentFactory, "list_implementations", classmethod(lambda _cls: implementations))
        statements.clear()
        assert await tenant_bootstrap._upsert_system_agents(db) == count
        return len(statements)

    async def rows() -> dict[str, sa.Row]:
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text("SELECT name, id, description, archived_at, updated_at FROM agents ORDER BY name")
            )
            return {row.name: row for row in result}

    def record(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    created = [await converge(3), await converge(30)]
    unchanged = [await converge(3), await converge(30)]
    assert created[0] == created[1]
    assert unchanged == [created[0] - 1] * 2

    before = await rows()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("UPDATE agents SET description = 'stale' WHERE name = 'Batch1'"))
        await session.execute(sa.text("UPDATE agents SET archived_at = now() WHERE name = 'Batch2'"))
        await session.execute(sa.text("DELETE FROM agents WHERE name = 'Batch3'"))
        await session.commit()

    await converge(30)

    after = await rows()
    assert {name: (row.description, row.archived_at) for name, row in after.items()} == {
        name: (f"{name} from code", None) for name in before
    }
    assert {name for name, row in after.items() if row.updated_at != before[name].updated_at} == {
        "Batch1",
        "Batch2",
        "Batch3",
    }
    assert {name for name, row in after.items() if row.id != before[name].id} == {"Batch3"}


@pytest.mark.usefixtures("owned_tenant")
async def test_an_admin_override_committed_while_bootstrap_waits_is_kept(monkeypatch):
    """Bootstrap decides what to write from the row as the admin's transaction left it."""
    implementations = {
        name: SimpleNamespace(_agent_config=AgentConfig(name=name, description="from code"))
        for name in ("OverriddenAgent", "OtherAgent")
    }
    monkeypatch.setattr(AgentFactory, "list_implementations", classmethod(lambda _cls: implementations))
    db = await get_database()
    await tenant_bootstrap._upsert_system_agents(db)
    agent_id = (await _agent_row(db, "OverriddenAgent")).id
    for implementation in implementations.values():
        implementation._agent_config = implementation._agent_config.model_copy(update={"description": "newer code"})

    async with db.async_session_factory() as admin:
        await acquire_locks(admin, [agent_lock_key(agent_id)])
        admin_pid = await admin.scalar(sa.text("SELECT pg_backend_pid()"))
        bootstrap = asyncio.create_task(tenant_bootstrap._upsert_system_agents(db))
        async with db.async_session_factory() as observer, asyncio.timeout(10):
            while not await observer.scalar(
                sa.text("SELECT count(*) FROM pg_stat_activity WHERE :admin = ANY(pg_blocking_pids(pid))"),
                {"admin": admin_pid},
            ):
                assert not bootstrap.done(), "bootstrap did not wait for the agent's lock"
                await observer.rollback()
        await admin.execute(
            sa.text(
                "UPDATE agents SET description = 'from admin', extra_metadata = CAST(:metadata AS json) WHERE id = :id"
            ),
            {"id": agent_id, "metadata": json.dumps({SYSTEM_AGENT_OVERRIDDEN_FIELDS: ["description"]})},
        )
        await admin.commit()
    await bootstrap

    assert (await _agent_row(db, "OverriddenAgent")).description == "from admin"
    assert (await _agent_row(db, "OtherAgent")).description == "newer code"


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
    from framework.llm.model_registry import ModelSpec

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
    monkeypatch.setattr(AgentFactory, "list_implementations", classmethod(lambda _cls: dict(implementations)))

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
