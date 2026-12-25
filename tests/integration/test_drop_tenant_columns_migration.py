"""0483 drops the last tenant label columns, stops on rows that differ only by label, and downgrades losslessly."""

import asyncio
import importlib

from alembic import command
import psycopg
import pytest

from agentflow_core._migration_imports import migration_imports
from agentflow_core.tenant_discovery import build_tenant_database_url

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

with migration_imports():
    MIGRATION = importlib.import_module("agentflow_core.migrations.versions.0483_drop_tenant_columns")
_LABEL_COLUMNS = (
    ("scheduled_jobs", "tenant_id"),
    ("client_request_cancellation_fences", "tenant_id"),
    ("evaluation_request_receipts", "tenant_id"),
    ("principal_display_profiles", "tenant_name"),
    ("conversation_runs", "retained_stop_tenant_id"),
)


async def _label_columns(url: str) -> set[tuple[str, str]]:
    async with await psycopg.AsyncConnection.connect(url) as connection:
        rows = await (
            await connection.execute(
                "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'"
            )
        ).fetchall()
    return {(table, column) for table, column in rows} & set(_LABEL_COLUMNS)


async def test_rows_differing_only_by_label_stop_the_upgrade_and_the_downgrade_restores_labels(database_at):
    with database_at(MIGRATION.down_revision) as (config, engine):
        tenant = engine.url.database
        url = build_tenant_database_url(tenant)
        async with await psycopg.AsyncConnection.connect(url) as connection:
            await connection.execute(
                "INSERT INTO scheduled_jobs (tenant_id, job_type, schedule) "
                "VALUES (%s, 'probe', '0 * * * *'), ('restored-elsewhere', 'probe', '0 * * * *')",
                (tenant,),
            )
            await connection.execute(
                "INSERT INTO principal_display_profiles "
                "(tenant_name, principal_id, scope_partition_key, display_name, source, observed_at) "
                "VALUES (%s, 'user:probe', '', 'Probe', 'verified_auth', now())",
                (tenant,),
            )

        with pytest.raises(RuntimeError, match="scheduled_jobs") as stopped:
            await asyncio.to_thread(command.upgrade, config, MIGRATION.revision)
        assert "principal_display_profiles" not in str(stopped.value)
        assert await _label_columns(url) == set(_LABEL_COLUMNS)

        async with await psycopg.AsyncConnection.connect(url) as connection:
            await connection.execute("DELETE FROM scheduled_jobs WHERE tenant_id = 'restored-elsewhere'")
        await asyncio.to_thread(command.upgrade, config, MIGRATION.revision)
        assert await _label_columns(url) == set()
        async with await psycopg.AsyncConnection.connect(url) as connection:
            assert await (await connection.execute("SELECT job_type FROM scheduled_jobs")).fetchall() == [("probe",)]
            assert await (
                await connection.execute("SELECT principal_id FROM principal_display_profiles")
            ).fetchall() == [("user:probe",)]

        await asyncio.to_thread(command.downgrade, config, MIGRATION.down_revision)
        assert await _label_columns(url) == set(_LABEL_COLUMNS)
        async with await psycopg.AsyncConnection.connect(url) as connection:
            assert await (await connection.execute("SELECT tenant_id FROM scheduled_jobs")).fetchall() == [(tenant,)]
            assert await (
                await connection.execute("SELECT tenant_name FROM principal_display_profiles")
            ).fetchall() == [(tenant,)]
