"""Database-backed contract tests for the tool catalog's assigned-agents lookup."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.endpoints import management
from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, ToolModel
from framework.database.postgresql import PostgreSQLDatabase

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def _make_database() -> PostgreSQLDatabase:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    return database


async def test_active_agents_by_tool_id_filters_inactive_rows_and_orders_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = await _make_database()
    suffix = uuid4().hex
    beta_agent_id = f"catalog-agents-beta-{suffix}"
    alpha_agent_id = f"catalog-agents-alpha-{suffix}"
    inactive_agent_id = f"catalog-agents-inactive-{suffix}"
    unassigned_agent_id = f"catalog-agents-unassigned-{suffix}"
    active_tool_id = uuid4()
    deactivated_tool_id = uuid4()
    active_tool_name = f"catalog_agents_active_{suffix}"
    deactivated_tool_name = f"catalog_agents_deactivated_{suffix}"

    async def fake_get_database():
        return database

    monkeypatch.setattr(management, "get_database", fake_get_database)

    try:
        async with database.async_session_factory() as session:
            session.add_all(
                [
                    Agent(id=beta_agent_id, name=f"beta-agent-{suffix}", is_system_agent=False),
                    Agent(id=alpha_agent_id, name=f"Alpha-Agent-{suffix}", is_system_agent=False),
                    Agent(id=inactive_agent_id, name=f"gamma-agent-{suffix}", is_system_agent=False, is_active=False),
                    Agent(id=unassigned_agent_id, name=f"delta-agent-{suffix}", is_system_agent=False),
                    ToolModel(
                        id=active_tool_id,
                        name=active_tool_name,
                        description="active catalog probe",
                        source="custom",
                        is_active=True,
                    ),
                    ToolModel(
                        id=deactivated_tool_id,
                        name=deactivated_tool_name,
                        description="deactivated catalog probe",
                        source="custom",
                        is_active=True,
                    ),
                ]
            )
            await session.commit()

        await database.assign_tool_to_agent(beta_agent_id, str(active_tool_id))
        await database.assign_tool_to_agent(alpha_agent_id, str(active_tool_id))
        # Active agent whose assignment row was flipped off must not appear.
        await database.assign_tool_to_agent(unassigned_agent_id, str(active_tool_id))
        await database.unassign_tool_from_agent(unassigned_agent_id, str(active_tool_id))
        # Assignments of a tool that is later globally deactivated must not appear.
        await database.assign_tool_to_agent(beta_agent_id, str(deactivated_tool_id))
        async with database.async_session_factory() as session:
            await session.execute(
                text("UPDATE tools SET is_active = false WHERE id = :tool_id"),
                {"tool_id": deactivated_tool_id},
            )
            # Inactive agents must not appear; insert its row directly because
            # assign_tool_to_agent rejects inactive agents.
            await session.execute(
                text("""
                    INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                    VALUES (:agent_id, :tool_id, '{}'::jsonb, true, 'user')
                """),
                {"agent_id": inactive_agent_id, "tool_id": active_tool_id},
            )
            await session.commit()

        agents_map = await management._active_agents_by_tool_id()
        active_tool_agents = agents_map.get(str(active_tool_id), [])

        assert [(agent.id, agent.name) for agent in active_tool_agents] == [
            (alpha_agent_id, f"Alpha-Agent-{suffix}"),
            (beta_agent_id, f"beta-agent-{suffix}"),
        ]
        assert str(deactivated_tool_id) not in agents_map

        single_map = await management._active_agents_by_tool_id(str(active_tool_id))
        assert set(single_map) == {str(active_tool_id)}
        assert [(agent.id, agent.name) for agent in single_map[str(active_tool_id)]] == [
            (alpha_agent_id, f"Alpha-Agent-{suffix}"),
            (beta_agent_id, f"beta-agent-{suffix}"),
        ]
        assert await management._active_agents_by_tool_id(str(deactivated_tool_id)) == {}
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(CAST(:agent_ids AS text[]))"),
                {"agent_ids": [beta_agent_id, alpha_agent_id, inactive_agent_id, unassigned_agent_id]},
            )
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [active_tool_name, deactivated_tool_name]},
            )
            await session.commit()
        await database.close()
