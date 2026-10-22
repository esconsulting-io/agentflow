"""Warm catalog reads must not bootstrap or hydrate runtimes as cardinality grows."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from app.endpoints import mention_types, meta, subagents
from framework.agents.agent_factory import AgentFactory
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.tenant_bootstrap import BootstrapResult
from framework.database.connection import get_database
from framework.database.migration_models import Agent, AgentSkills, AgentSubagents, AgentTools, SkillModel, ToolModel
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_agent_list_is_read_only_bounded_and_observes_revocation(processing_tenant, monkeypatch):
    db = await get_database()
    agent_ids = [str(uuid4()) for _ in range(50)]
    tool_id, skill_id = uuid4(), uuid4()
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(
                    id=agent_id,
                    name="MainAgent" if index == 0 else f"CatalogAgent{index}",
                    is_system_agent=index == 0,
                    description=f"Catalog description {index}",
                    extra_metadata={"label": f"Catalog Label {index}", "mention_type_keys": []},
                )
                for index, agent_id in enumerate(agent_ids)
            ]
        )
        session.add(ToolModel(id=tool_id, name="catalog_read_tool", description="Catalog fixture", source="custom"))
        session.add(SkillModel(id=skill_id, name="catalog_read_skill", description="Catalog fixture", body="Skill"))
        await session.flush()
        session.add_all([AgentTools(agent_id=agent_id, tool_id=tool_id) for agent_id in agent_ids])
        session.add_all([AgentSkills(agent_id=agent_id, skill_id=skill_id) for agent_id in agent_ids])
        session.add_all([AgentSubagents(parent_id=agent_ids[0], child_id=agent_id) for agent_id in agent_ids[1:]])
        await session.commit()

    # The first read bootstraps the tenant through the registry, once; this
    # fixture owns the catalog rows, so convergence itself is stubbed.
    bootstraps = []

    async def converged(_db):
        bootstraps.append(1)
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", converged)
    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(meta, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"auth0|catalog-{uuid4()}", tenant_name=processing_tenant)

    async def forbidden_runtime(*_args, **_kwargs):
        raise AssertionError("Metadata listing constructed an executable graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden_runtime)
    statements, checkouts, opens = [], [], []
    engine = db.engine.sync_engine

    def query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    def checkout(*_args):
        checkouts.append(1)

    def connect(*_args):
        opens.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    event.listen(engine, "connect", connect)
    try:
        for count in (1, 10, 50):
            async with db.async_session_factory() as session:
                await session.execute(
                    text("UPDATE agents SET is_active = (id = ANY(:ids))"), {"ids": agent_ids[:count]}
                )
                await session.commit()
            statements.clear()
            checkouts.clear()
            opens.clear()
            if not bootstraps:
                await meta.list_agents(current_user=principal)
                statements.clear()
                checkouts.clear()
                opens.clear()
            payload = await meta.list_agents(current_user=principal)
            assert bootstraps == [1]
            assert {agent["id"] for agent in payload} == set(agent_ids[:count])
            assert len(statements) == 6
            assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
            assert len(checkouts) == 1
            assert opens == []
            main = next(agent for agent in payload if agent["id"] == agent_ids[0])
            assert main["role"] == "agent"
            assert main["display_name"] == "Catalog Label 0 Agent"
            assert main["sub_agent_count"] == count - 1
            assert main["tool_count"] == main["skill_count"] == 1
            assert main["prompt_chips"] == [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS]
            assert engine.pool.checkedout() == 0

            statements.clear()
            checkouts.clear()
            children = await subagents.list_sub_agents(id=agent_ids[0], current_user=principal)
            assert {child.id for child in children} == set(agent_ids[1:count])
            assert all(child.tool_count == 1 and child.skill_ids == [str(skill_id)] for child in children)
            assert len(statements) <= 8
            assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
            assert len(checkouts) == 1
            assert engine.pool.checkedout() == 0

            statements.clear()
            checkouts.clear()
            manifest = await mention_types.get_agent_mention_manifest(
                id=agent_ids[0], current_user=principal, credentials=None
            )
            assert manifest["agent_id"] == agent_ids[0]
            assert manifest["mention_types"] == []
            assert len(statements) == 3
            assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
            assert len(checkouts) == 1
            assert opens == []
            assert engine.pool.checkedout() == 0

        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET is_active = false WHERE id = :id"), {"id": tool_id})
            await session.commit()
        assert all(agent["tool_count"] == 0 for agent in await meta.list_agents(current_user=principal))

        # Metadata validation must retain the execution boundary's fail-closed
        # treatment of invalid optional and required configurations.
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agents SET extra_metadata = CAST(:policy AS json) WHERE id = :id"),
                {"id": agent_ids[-1], "policy": json.dumps({"require_approval": "invalid"})},
            )
            await session.commit()
        assert agent_ids[-1] not in {agent["id"] for agent in await meta.list_agents(current_user=principal)}
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE agents SET is_active = false WHERE id = :id"), {"id": agent_ids[0]})
            await session.commit()
        with pytest.raises(AgentRegistryUnavailable, match="missing or inactive"):
            await meta.list_agents(current_user=principal)
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
        event.remove(engine, "connect", connect)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": agent_ids})
            await session.execute(text("DELETE FROM tools WHERE id = :id"), {"id": tool_id})
            await session.execute(text("DELETE FROM skills WHERE id = :id"), {"id": skill_id})
            await session.commit()


async def test_agent_list_skips_only_the_agent_with_a_malformed_authority_row(processing_tenant, monkeypatch):
    db = await get_database()
    main_id, healthy_id, broken_id, tool_id = (str(uuid4()) for _ in range(4))
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_active = false"))
        session.add_all(
            [
                Agent(id=main_id, name="MainAgent", is_system_agent=True, description="main"),
                Agent(id=healthy_id, name="AuthorityHealthyAgent", is_system_agent=False, description="healthy"),
                Agent(id=broken_id, name="AuthorityBrokenAgent", is_system_agent=False, description="broken"),
            ]
        )
        session.add(ToolModel(id=tool_id, name="authority_fixture_tool", description="fixture", source="custom"))
        await session.flush()
        session.add(AgentTools(agent_id=broken_id, tool_id=tool_id))
        await session.execute(text("UPDATE tools SET configuration = '[]'::jsonb WHERE id = :id"), {"id": tool_id})
        await session.commit()

    async def converged(_db):
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", converged)
    registry = DatabaseBackedRegistry()
    await registry.ensure_tenant_ready()
    monkeypatch.setattr(meta, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"auth0|catalog-{uuid4()}", tenant_name=processing_tenant)
    checkouts = []

    def checkout(*_args):
        checkouts.append(1)

    engine = db.engine.sync_engine
    event.listen(engine, "checkout", checkout)
    try:
        payload = await meta.list_agents(current_user=principal)
        assert {agent["id"] for agent in payload} == {main_id, healthy_id}
        assert len(checkouts) == 1
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [main_id, healthy_id, broken_id]}
            )
            await session.execute(text("DELETE FROM tools WHERE id = :id"), {"id": tool_id})
            await session.commit()
