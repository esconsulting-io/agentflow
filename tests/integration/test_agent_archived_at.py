"""agents.archived_at is the agent's lifecycle column; is_active follows it for the previous release."""

from __future__ import annotations

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text

from agentflow_core._migration_imports import migration_imports
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def _flags(agent_id: str) -> tuple[bool, bool]:
    """(archived_at IS NULL, is_active) for one agent."""
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                text("SELECT archived_at IS NULL, is_active FROM agents WHERE id = :id"), {"id": agent_id}
            )
        ).one()
        return row[0], row[1]


async def _archived_at(agent_id: str):
    db = await get_database()
    async with db.async_session_factory() as session:
        return await session.scalar(text("SELECT archived_at FROM agents WHERE id = :id"), {"id": agent_id})


async def _listed_ids() -> set[str]:
    db = await get_database()
    return {str(agent.id) for agent in await AgentCatalogStore(db).list_agents(limit=None)}


async def _seed_agent() -> tuple[str, str]:
    agent_id, name = str(uuid4()), f"ArchivedAt{uuid4().hex[:8]}"
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=name, is_system_agent=False))
        await session.commit()
    return agent_id, name


async def test_retired_agent_is_hidden_and_restorable(_legacy_lifecycle_database, processing_tenant: str) -> None:
    """Fails when retiring an agent no longer hides it from the catalog, restoring does not bring it back, a second
    retirement moves the first retirement time, or the legacy is_active flag stops following archived_at (ES-1021)."""
    db = await get_database()
    agent_id, name = await _seed_agent()
    assert await _flags(agent_id) == (True, True)
    assert agent_id in await _listed_ids()
    assert await AgentDefinitionStore(db).get_agent_by_name(name) is not None

    retired = await AgentCatalogStore(db).update_agent(agent_id, {"is_active": False})
    assert retired is not None and retired.is_active is False
    assert await _flags(agent_id) == (False, False)
    assert agent_id not in await _listed_ids()
    assert await AgentDefinitionStore(db).get_agent_by_name(name) is None

    first_retirement = await _archived_at(agent_id)
    await AgentCatalogStore(db).update_agent(agent_id, {"is_active": False})
    assert await _archived_at(agent_id) == first_retirement

    restored = await AgentCatalogStore(db).update_agent(agent_id, {"is_active": True})
    assert restored is not None and restored.is_active is True
    assert await _flags(agent_id) == (True, True)
    assert agent_id in await _listed_ids()

    # The previous release (rolling deploy) retires and restores through is_active; archived_at follows.
    for is_active, expected in ((False, (False, False)), (True, (True, True))):
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agents SET is_active = :flag WHERE id = :id"), {"flag": is_active, "id": agent_id}
            )
            await session.commit()
        assert await _flags(agent_id) == expected

    # A previous-release insert of a retired row lands retired.
    legacy_id = str(uuid4())
    async with db.async_session_factory() as session:
        await session.execute(
            text("INSERT INTO agents (id, name, is_system_agent, is_active) VALUES (:id, :name, false, false)"),
            {"id": legacy_id, "name": f"LegacyRetired{uuid4().hex[:8]}"},
        )
        await session.commit()
    assert await _flags(legacy_id) == (False, False)

    # An update that sets neither column leaves both alone.
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET description = 'Renamed' WHERE id = :id"), {"id": legacy_id})
        await session.commit()
    assert await _flags(legacy_id) == (False, False)


async def test_migration_backfills_archived_at_from_the_flag(
    _legacy_lifecycle_database, processing_tenant: str
) -> None:
    """Fails when the expand migration loses a retired agent or retires a live one on upgrade, or the downgrade does
    not leave is_active as the record of which agents are retired (ES-1021)."""
    with migration_imports():
        migration = importlib.import_module("agentflow_core.migrations.versions.0504_agent_archived_at")
    db = await get_database()
    live_id, retired_id = str(uuid4()), str(uuid4())

    def apply(connection, *, downgrade: bool = False) -> None:
        context = MigrationContext.configure(connection)
        with Operations.context(context), context.begin_transaction():
            migration.downgrade() if downgrade else migration.upgrade()

    async with db.engine.connect() as connection:
        await connection.run_sync(lambda c: apply(c, downgrade=True))
    try:
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO agents (id, name, is_system_agent, is_active) "
                    "VALUES (:live, :live_name, false, true), (:retired, :retired_name, false, false)"
                ),
                {
                    "live": live_id,
                    "live_name": f"MigrationLive{uuid4().hex[:8]}",
                    "retired": retired_id,
                    "retired_name": f"MigrationRetired{uuid4().hex[:8]}",
                },
            )
            await session.commit()
    finally:
        async with db.engine.connect() as connection:
            await connection.run_sync(lambda c: apply(c))

    assert await _flags(live_id) == (True, True)
    assert await _flags(retired_id) == (False, False)
    async with db.async_session_factory() as session:
        backfilled = (
            await session.execute(
                text("SELECT archived_at = updated_at FROM agents WHERE id = :id"), {"id": retired_id}
            )
        ).scalar_one()
        indexes = set(
            (
                await session.execute(
                    text("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 'agents'::regclass")
                )
            ).scalars()
        )
    assert backfilled is True
    assert "idx_agents_is_active" not in indexes
