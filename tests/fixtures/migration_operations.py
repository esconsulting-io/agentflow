"""Exercise one historical migration on an owned test database without splitting its revision graph."""

from __future__ import annotations

import importlib
from typing import Literal

from alembic.migration import MigrationContext
from alembic.operations import Operations
import sqlalchemy as sa
from sqlalchemy.engine import URL, make_url

from agentflow_core._migration_imports import migration_imports


@migration_imports()
def apply_revision_operation(
    database_url: str | URL, revision: str, operation: Literal["upgrade", "downgrade"]
) -> None:
    if operation not in {"upgrade", "downgrade"}:
        raise ValueError("Expected a migration upgrade or downgrade")
    engine = sa.create_engine(make_url(database_url).set(drivername="postgresql+psycopg"))
    try:
        migration = importlib.import_module(f"agentflow_core.migrations.versions.{revision}")
        from agentflow_core.migrations.reconciled_history import frozen_upgrade_for_revision

        operation_fn = getattr(migration, operation)
        if operation == "upgrade":
            frozen_upgrade = frozen_upgrade_for_revision(revision)
            if frozen_upgrade is not None:
                operation_fn = frozen_upgrade
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            with context.begin_transaction(), Operations.context(context):
                operation_fn()
    finally:
        engine.dispose()
