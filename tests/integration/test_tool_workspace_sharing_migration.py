"""``tools.is_public``: existing tools stay shared on upgrade, and a downgrade never shares a private tool."""

from __future__ import annotations

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text

from agentflow_core._migration_imports import migration_imports
from agentflow_core.database.connection import get_database
from agentflow_core.migrations.irreversible import IrreversibleMigration

pytestmark = [pytest.mark.integration, pytest.mark.database]

with migration_imports():
    _MIGRATION = importlib.import_module("agentflow_core.migrations.versions.0508_tool_workspace_sharing")


def _apply(connection, *, downgrade: bool = False) -> None:
    context = MigrationContext.configure(connection)
    with Operations.context(context), context.begin_transaction():
        _MIGRATION.downgrade() if downgrade else _MIGRATION.upgrade()


async def _insert_tool(name: str) -> str:
    tool_id = str(uuid4())
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO tools (id, name, description, source) "
                "VALUES (CAST(:id AS uuid), :name, 'Migration probe', 'custom')"
            ),
            {"id": tool_id, "name": name},
        )
        await session.commit()
    return tool_id


async def _is_public(tool_id: str) -> bool:
    async with (await get_database()).async_session_factory() as session:
        return await session.scalar(text("SELECT is_public FROM tools WHERE id = CAST(:id AS uuid)"), {"id": tool_id})


async def test_upgrade_keeps_existing_tools_shared_and_downgrade_refuses_to_share_private_ones(
    processing_tenant: str,
) -> None:
    """Fails when the upgrade makes an existing tool private, or the downgrade drops the column while a private tool
    exists (which would share it with the whole workspace)."""
    db = await get_database()
    async with db.engine.connect() as connection:
        await connection.run_sync(lambda c: _apply(c, downgrade=True))
    try:
        existing = await _insert_tool(f"migration_existing_{uuid4().hex[:8]}")
    finally:
        async with db.engine.connect() as connection:
            await connection.run_sync(_apply)
    assert await _is_public(existing) is True

    private = str(uuid4())
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO tools (id, name, description, source, is_public) "
                "VALUES (CAST(:id AS uuid), :name, 'Migration probe', 'custom', false)"
            ),
            {"id": private, "name": f"migration_private_{uuid4().hex[:8]}"},
        )
        await session.commit()
    async with db.engine.connect() as connection:
        with pytest.raises(IrreversibleMigration):
            await connection.run_sync(lambda c: _apply(c, downgrade=True))
    assert await _is_public(private) is False
