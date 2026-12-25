"""Concurrent-index retry repairs an invalid remnant and skips unrelated backlog."""

import importlib
import os
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


def test_financial_queue_index_repairs_interrupted_build_and_bounds_foreign_backlog(monkeypatch):
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url, isolation_level="AUTOCOMMIT")
    schema = "projection_index_" + uuid4().hex
    migration = importlib.import_module("agentflow_core.migrations.versions.0445_financial_projection_queue")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
            connection.exec_driver_sql(f"SET search_path TO {schema}")
            connection.exec_driver_sql(
                "CREATE TABLE persistence_outbox(id int, handler text, next_retry_at timestamptz)"
            )
            connection.exec_driver_sql(
                "INSERT INTO persistence_outbox SELECT i, 'foreign_callback', '2000-01-01' "
                "FROM generate_series(1, 10000) i"
            )
            connection.exec_driver_sql(
                "INSERT INTO persistence_outbox VALUES (10001, 'record_llm_usage', '2001-01-01')"
            )
            connection.exec_driver_sql("CREATE TABLE scheduled_jobs(tenant_id text, job_type text, active boolean)")
            connection.exec_driver_sql(
                "INSERT INTO scheduled_jobs VALUES "
                "('running-old-worker', 'funder_settlement_delivery', true), "
                "('operator-disabled', 'funder_settlement_delivery', false)"
            )
            active_schedules = (
                "SELECT tenant_id FROM scheduled_jobs WHERE active AND job_type = 'funder_settlement_delivery'"
            )
            connection.commit()
            # Failed concurrent builds leave a named invalid index. IF NOT EXISTS alone loses the repair.
            with pytest.raises(sa.exc.IntegrityError):
                connection.exec_driver_sql(
                    f"CREATE UNIQUE INDEX CONCURRENTLY {migration._INDEX} ON persistence_outbox(next_retry_at)"
                )
            connection.rollback()
            assert (
                connection.scalar(
                    sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"),
                    {"name": migration._INDEX},
                )
                is False
            )
            connection.commit()
            context = MigrationContext.configure(connection)
            monkeypatch.setattr(migration, "op", Operations(context))
            with context.begin_transaction():
                migration.upgrade()
            assert connection.scalars(sa.text(active_schedules)).all() == ["running-old-worker"]
            assert (
                connection.scalar(
                    sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"),
                    {"name": migration._INDEX},
                )
                is True
            )
            connection.exec_driver_sql("ANALYZE persistence_outbox")
            plan = connection.exec_driver_sql(
                "EXPLAIN (FORMAT JSON) SELECT id FROM persistence_outbox "
                "WHERE next_retry_at <= NOW() AND handler IN "
                "('record_llm_usage', 'record_llm_request_snapshot', 'release_llm_budget_reservations') "
                "ORDER BY next_retry_at LIMIT 1 FOR UPDATE SKIP LOCKED"
            ).scalar_one()
            assert migration._INDEX in str(plan)
            assert connection.exec_driver_sql("SELECT count(*) FROM persistence_outbox").scalar_one() == 10001
            connection.commit()
            with context.begin_transaction():
                migration.upgrade()  # A valid index survives retry.
                migration.downgrade()
            assert connection.scalar(sa.text("SELECT to_regclass(:name)"), {"name": migration._INDEX}) is None
            assert connection.scalars(sa.text(active_schedules)).all() == ["running-old-worker"]
    finally:
        with engine.connect() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        engine.dispose()
