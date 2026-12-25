"""Core-owned Alembic environment for one extension migration lineage.

The lineage runs under the same connection envelope as core (``migrations.connection_envelope``: the operator's lock
and statement timeouts, one transaction per revision) and under the public-schema DDL guard
(``framework.extensions.public_ddl_guard``): a revision that changes core-owned ``public`` DDL rolls back and fails.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from alembic import context
from alembic.runtime.migration import MigrationContext, MigrationInfo
from sqlalchemy.schema import CreateSchema

from agentflow_core._migration_imports import migration_imports
from agentflow_core.extensions.public_ddl_guard import assert_public_schema_unchanged, snapshot_public_schema
from agentflow_core.migrations.connection_envelope import create_migration_engine, migration_context_options
from agentflow_core.migrations.schema_contract import get_database_url

config = context.config

schema_value = config.attributes.get("version_table_schema")
if not isinstance(schema_value, str) or not schema_value:
    raise RuntimeError("Extension migration version_table_schema is required")
schema: str = schema_value
extension_id = str(config.attributes.get("extension_id", schema))


def run_migrations_offline() -> None:
    raise RuntimeError("Offline SQL generation is not supported for extension migrations")


def run_migrations_online() -> None:
    # search_path is a session startup option, so it holds for every per-revision transaction.
    connectable = create_migration_engine(get_database_url(config), search_path=(schema, "public"))
    try:
        with connectable.connect() as raw_connection:
            with raw_connection.begin():
                raw_connection.execute(CreateSchema(schema, if_not_exists=True))
                public_before = snapshot_public_schema(raw_connection)

            def guard_public_schema(
                ctx: MigrationContext, step: MigrationInfo, heads: Collection[Any], run_args: Mapping[str, Any]
            ) -> None:
                del heads, run_args  # Alembic passes every callback argument by keyword; only two are needed here.
                # Runs inside the revision's own transaction, before it commits: a violation rolls the revision back.
                assert ctx.connection is not None
                assert_public_schema_unchanged(
                    ctx.connection, public_before, extension_id=extension_id, revision=step.up_revision_id or "base"
                )

            connection = raw_connection.execution_options(schema_translate_map={None: schema})
            context.configure(
                connection=connection,
                target_metadata=None,
                include_schemas=True,
                version_table="alembic_version",
                version_table_schema=schema,
                on_version_apply=guard_public_schema,
                **migration_context_options(),
            )

            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


with migration_imports(extension=True):
    if context.is_offline_mode():
        run_migrations_offline()
    else:
        run_migrations_online()
