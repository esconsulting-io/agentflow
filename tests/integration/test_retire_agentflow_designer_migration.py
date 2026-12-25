"""Migration 0511 archives the reverted ``AgentflowDesigner`` system agent so ``/agents`` stops skipping it."""

from __future__ import annotations

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text

from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent

pytestmark = [pytest.mark.integration, pytest.mark.database]

_MIGRATION = importlib.import_module("agentflow_core.migrations.versions.0511_retire_agentflow_designer")
_DESIGNER_ID = "35e3fbd6-e145-46f2-b091-8db7e53b4ea2"
_DESIGNER_NAME = "AgentflowDesigner"


async def test_only_the_live_designer_system_row_is_archived_once(
    processing_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = await get_database()
    tenant_owned = str(uuid4())
    async with db.async_session_factory() as session:
        # A tenant agent that took the name is the tenant's, not the reverted system agent.
        session.add(Agent(id=tenant_owned, name=_DESIGNER_NAME, is_system_agent=False))
        await session.commit()

    async def run(step) -> None:
        async with db.async_session_factory() as session:
            connection = await session.connection()

            def apply(sync_connection):
                monkeypatch.setattr(_MIGRATION, "op", Operations(MigrationContext.configure(sync_connection)))
                step()

            await connection.run_sync(apply)
            await session.commit()

    async def upgrade() -> None:
        await run(_MIGRATION.upgrade)

    async def archived_at(agent_id: str):
        async with db.async_session_factory() as session:
            return await session.scalar(text("SELECT archived_at FROM agents WHERE id = :id"), {"id": agent_id})

    await upgrade()
    assert await archived_at(tenant_owned) is None

    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": tenant_owned})
        session.add(Agent(id=_DESIGNER_ID, name=_DESIGNER_NAME, is_system_agent=True))
        await session.commit()

    await upgrade()
    retired = await archived_at(_DESIGNER_ID)
    assert retired is not None

    # Repeating the upgrade keeps the first retirement time; the row itself is never deleted.
    await upgrade()
    assert await archived_at(_DESIGNER_ID) == retired

    await run(_MIGRATION.downgrade)
    assert await archived_at(_DESIGNER_ID) is None
