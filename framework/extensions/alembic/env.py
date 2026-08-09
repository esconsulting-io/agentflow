"""Core-owned Alembic environment for one extension migration lineage."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, pool, text
from sqlalchemy.schema import CreateSchema

from migrations.schema_contract import get_database_url

config = context.config

schema_value = config.attributes.get("version_table_schema")
if not isinstance(schema_value, str) or not schema_value:
    raise RuntimeError("Extension migration version_table_schema is required")
schema: str = schema_value


def run_migrations_offline() -> None:
    raise RuntimeError("Offline SQL generation is not supported for extension migrations")


def run_migrations_online() -> None:
    connectable = create_engine(get_database_url(config), poolclass=pool.NullPool)
    try:
        with connectable.connect() as raw_connection:
            with raw_connection.begin():
                raw_connection.execute(CreateSchema(schema, if_not_exists=True))

            connection = raw_connection.execution_options(schema_translate_map={None: schema})
            context.configure(
                connection=connection,
                target_metadata=None,
                include_schemas=True,
                version_table="alembic_version",
                version_table_schema=schema,
            )

            with context.begin_transaction():
                connection.execute(
                    text("SELECT pg_catalog.set_config('search_path', :search_path, true)"),
                    {"search_path": f"{schema},public"},
                )
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
