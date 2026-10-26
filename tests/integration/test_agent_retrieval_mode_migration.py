"""Real PostgreSQL default, constraint, persistence, and downgrade behavior."""

import importlib
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from framework.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.asyncio
async def test_retrieval_mode_migration_preserves_agents_and_rejects_invalid_storage(monkeypatch):
    migration = importlib.import_module("migrations.versions.0263_agent_retrieval_mode")
    engine = create_async_engine(parse_database_url(os.environ["DATABASE_URL"]).connection_string)
    try:
        async with engine.begin() as connection:
            await connection.execute(sa.text("CREATE TEMP TABLE agents (id TEXT PRIMARY KEY) ON COMMIT DROP"))
            await connection.execute(sa.text("INSERT INTO agents (id) VALUES ('existing')"))

            def upgrade(bind):
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(bind)))
                migration.upgrade()

            await connection.run_sync(upgrade)
            await connection.execute(sa.text("INSERT INTO agents (id) VALUES ('new')"))
            assert (
                await connection.execute(sa.text("SELECT retrieval_mode FROM agents ORDER BY id"))
            ).scalars().all() == [
                "both",
                "both",
            ]
            await connection.execute(sa.text("UPDATE agents SET retrieval_mode='tool_calls' WHERE id='existing'"))
            assert (
                await connection.execute(sa.text("SELECT retrieval_mode FROM agents WHERE id='existing'"))
            ).scalar_one() == "tool_calls"
            for invalid in ("AUTO", " tool_calls", None):
                with pytest.raises(sa.exc.IntegrityError):
                    async with connection.begin_nested():
                        await connection.execute(
                            sa.text("UPDATE agents SET retrieval_mode=:mode WHERE id='new'"), {"mode": invalid}
                        )
            await connection.run_sync(
                lambda bind: monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(bind)))
            )
            await connection.run_sync(lambda _bind: migration.downgrade())
            assert (await connection.execute(sa.text("SELECT id FROM agents ORDER BY id"))).scalars().all() == [
                "existing",
                "new",
            ]
    finally:
        await engine.dispose()
