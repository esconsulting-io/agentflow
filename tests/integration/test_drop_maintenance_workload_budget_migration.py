"""PostgreSQL proof for forward removal of the reverted maintenance budget schema."""

from __future__ import annotations

import importlib
import os
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]

_INDEX_NAME = "llm_usage_events_named_workload_month_idx"
_CONSTRAINT_NAME = "tenant_config_maintenance_budget_check"


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def _budget_schema(connection: sa.Connection, schema: str) -> tuple[set[str], set[str], set[str]]:
    inspector = sa.inspect(connection)
    columns = {column["name"] for column in inspector.get_columns("tenant_config", schema=schema)}
    constraints = {item["name"] for item in inspector.get_check_constraints("tenant_config", schema=schema)}
    indexes = {item["name"] for item in inspector.get_indexes("llm_usage_events", schema=schema)}
    return columns, constraints, indexes


def test_forward_cleanup_removes_and_downgrade_restores_maintenance_budget_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0228_drop_maintenance_workload_budget"))
    engine = sa.create_engine(_sync_url())
    schema = f"test_drop_maintenance_budget_{uuid4().hex}"

    with engine.connect() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(sa.text(f'SET search_path TO "{schema}"'))
        connection.execute(
            sa.text(
                f"""
                CREATE TABLE tenant_config (
                    id UUID PRIMARY KEY,
                    maintenance_monthly_budget_usd NUMERIC(10, 2),
                    CONSTRAINT {_CONSTRAINT_NAME}
                        CHECK (
                            maintenance_monthly_budget_usd IS NULL
                            OR maintenance_monthly_budget_usd >= 0
                        )
                );
                CREATE TABLE llm_usage_events (
                    tenant_name TEXT NOT NULL,
                    agent_name TEXT,
                    agent_id TEXT,
                    created_at TIMESTAMPTZ NOT NULL
                );
                CREATE INDEX {_INDEX_NAME}
                    ON llm_usage_events (tenant_name, agent_name, created_at DESC)
                    WHERE agent_name IS NOT NULL AND agent_id IS NULL;
                """
            )
        )
        connection.commit()

        def run_migration(operation) -> None:
            context = MigrationContext.configure(connection)
            monkeypatch.setattr(migration, "op", Operations(context))
            with context.begin_transaction():
                operation()

        try:
            run_migration(migration.upgrade)
            columns, constraints, indexes = _budget_schema(connection, schema)
            assert "maintenance_monthly_budget_usd" not in columns
            assert _CONSTRAINT_NAME not in constraints
            assert _INDEX_NAME not in indexes

            # Reflection opens an implicit SQLAlchemy transaction. End it
            # before the downgrade starts its own migration transaction.
            connection.commit()
            run_migration(migration.downgrade)
            columns, constraints, indexes = _budget_schema(connection, schema)
            assert "maintenance_monthly_budget_usd" in columns
            assert _CONSTRAINT_NAME in constraints
            assert _INDEX_NAME in indexes

            definition = connection.scalar(
                sa.text(
                    """
                    SELECT pg_get_indexdef(index_relation.oid)
                    FROM pg_class AS index_relation
                    JOIN pg_namespace AS namespace
                      ON namespace.oid = index_relation.relnamespace
                    WHERE namespace.nspname = :schema
                      AND index_relation.relname = :index_name
                    """
                ),
                {"schema": schema, "index_name": _INDEX_NAME},
            )
            assert definition is not None
            assert "(tenant_name, agent_name, created_at DESC)" in definition
            assert "((agent_name IS NOT NULL) AND (agent_id IS NULL))" in definition
        finally:
            connection.rollback()
            connection.execute(sa.text("SET search_path TO public"))
            connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
            connection.commit()

    engine.dispose()
