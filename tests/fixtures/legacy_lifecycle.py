"""Run old writers and historical migrations against the schema they require."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations

from agentflow_core._migration_imports import migration_imports


@asynccontextmanager
async def legacy_lifecycle_schema(db) -> AsyncIterator[None]:
    """Restore the real 0509 columns and triggers on a disposable tenant, then exercise the drop again."""
    with migration_imports():
        migration = importlib.import_module("agentflow_core.migrations.versions.0510_drop_lifecycle_flags")

    def apply(connection, action):
        context = MigrationContext.configure(connection)
        with Operations.context(context), context.begin_transaction():
            action()

    async with db.engine.connect() as connection:
        await connection.run_sync(apply, migration.downgrade)
    try:
        yield
    finally:
        async with db.engine.connect() as connection:
            await connection.run_sync(apply, migration.upgrade)
