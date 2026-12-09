"""Pre-migration audits inspect old tenants without admitting runtime work or writing data."""

import asyncio
import uuid

from alembic import command
import psycopg
from psycopg import sql
import pytest
import sqlalchemy as sa

from framework.artifacts.defaults import load_artifact_defaults
from framework.database import base as database_base
from framework.database.connection import close_database, get_database, tenant_context
from framework.database.errors import TenantSchemaNotReady
from framework.database.operator import readonly_tenant_connection
from framework.database.tenant_provisioning import TenantProvisioner
from framework.extensions.migrations import alembic_config_for_target, build_migration_plan
from framework.tenant_discovery import build_tenant_database_url
from scripts import audit_workload_readiness
from scripts.audit_artifact_catalog_collisions import audit_catalogs, audit_tenant

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("pgbouncer_mode", [False, True])
async def test_private_archived_collision_is_reported_without_catalog_writes(monkeypatch, pgbouncer_mode):
    tenant = "catalog-preflight-" + uuid.uuid4().hex[:12]
    missing = "missing-preflight-" + uuid.uuid4().hex[:12]
    provisioner = TenantProvisioner()
    created = False
    try:
        created = await provisioner.create_database(tenant)
        assert created
        url = build_tenant_database_url(tenant)
        target = build_migration_plan([]).targets[0]
        # The actual adopted197 schema, not a current schema with an old version label.
        await asyncio.to_thread(
            command.upgrade, alembic_config_for_target(target, database_url=url), "0394_connections"
        )
        admin = await provisioner._connect_admin_database()
        try:
            await admin.execute(
                sql.SQL("ALTER DATABASE {} SET timezone TO 'America/New_York'").format(sql.Identifier(tenant))
            )
        finally:
            await admin.close()
        monkeypatch.delenv("TENANT", raising=False)
        monkeypatch.setenv("TENANT_NAMES", tenant)
        # Exercise the supported cache-disabled mode against real PostgreSQL;
        # this does not claim a separately deployed PgBouncer proxy.
        monkeypatch.setenv("DB_PGBOUNCER_MODE", "true" if pgbouncer_mode else "false")
        monkeypatch.setattr(database_base._pgbouncer_mode, "value", None)
        defaults = load_artifact_defaults()
        selected = {default.name: default for default in defaults}
        chart, metric = selected["chart"], selected["metric"]
        custom_id = uuid.uuid4()
        async with await psycopg.AsyncConnection.connect(url) as connection:
            assert (await (await connection.execute("SHOW timezone")).fetchone())[0] == "America/New_York"
            await connection.execute(
                "INSERT INTO artifacts(id,name,description,body,label,created_by_user_id,"
                "owner_scope,available,is_active) "
                "VALUES(%s,%s,'Private customer chart','Private teaching must not appear in the report',"
                "'Private chart','catalog-owner',"
                '\'{"provider":"fixture","scope_type":"user","scope_id":"catalog-owner"}\',false,false),'
                "(%s,%s,'Matching default','','Metric',NULL,NULL,true,true)",
                (custom_id, chart.name, uuid.UUID(metric.id), metric.name),
            )
            await connection.execute(
                "INSERT INTO batch_jobs(id,status,metadata,run_after) "
                "VALUES(%s,'queued','{\"operation\":\"tool_async\"}',NOW()+INTERVAL '30 days')",
                ("preflight-" + uuid.uuid4().hex,),
            )

        async def snapshot():
            async with await psycopg.AsyncConnection.connect(url) as connection:
                return {
                    table: await (
                        await connection.execute(f"SELECT row_to_json(t) FROM {table} t ORDER BY row_to_json(t)::text")
                    ).fetchall()
                    for table in ("artifacts", "batch_jobs", "persistence_outbox", "scheduled_jobs", "alembic_version")
                }

        before = await snapshot()
        read_only = []
        statements = []

        def observe(connection, cursor, statement, parameters, context, executemany):
            if (
                "JOIN unnest" in statement
                or "AS due_scheduled_jobs" in statement
                or "'batch_job' AS family" in statement
            ):
                cursor.execute("SHOW transaction_read_only")
                mode = cursor.fetchone()[0]
                cursor.execute("SHOW timezone")
                zone = cursor.fetchone()[0]
                cursor.execute("SHOW statement_timeout")
                statement_timeout = cursor.fetchone()[0]
                cursor.execute("SHOW lock_timeout")
                read_only.append((mode, zone, statement_timeout, cursor.fetchone()[0]))
                statements.append(statement)

        sa.event.listen(sa.engine.Engine, "before_cursor_execute", observe)
        try:
            report = await audit_tenant(tenant, defaults)
            backlog = await audit_workload_readiness._read_backlog(tenant)
        finally:
            sa.event.remove(sa.engine.Engine, "before_cursor_execute", observe)
        assert report == {
            "tenant": tenant,
            "collisions": [{"name": chart.name, "existing_id": str(custom_id), "default_id": chart.id}],
            "error": None,
        }
        assert len(statements) == 3  # One catalog query and two workload queries, regardless of row count.
        assert read_only == [("on", "UTC", "30s", "1s")] * 3
        assert backlog["scope_snapshot_inventory"].counts == {"batch_job": {"missing": 1}}
        assert backlog["due_scheduled_jobs"] == backlog["claimable_outbox_entries"] == 0
        # A committed write attempt must fail at PostgreSQL, not merely be rolled back by the caller.
        with pytest.raises(sa.exc.DBAPIError) as denied:
            async with readonly_tenant_connection(tenant) as connection:
                await connection.execute(sa.text("DELETE FROM artifacts"))
                await connection.commit()
        assert denied.value.orig.sqlstate == "25006"
        async with tenant_context(tenant):
            with pytest.raises(TenantSchemaNotReady, match="Tenant migration is pending"):
                await get_database()
        assert await snapshot() == before
        async with await psycopg.AsyncConnection.connect(url) as connection:
            await connection.execute("DELETE FROM artifacts WHERE id=%s", (custom_id,))
        assert await audit_tenant(tenant, defaults) == {"tenant": tenant, "collisions": [], "error": None}
        # An absent tenant is an explicit read failure, never provisioned by the audit.
        assert await audit_catalogs([missing], defaults) == [
            {"tenant": missing, "collisions": [], "error": "catalog_read_failed"}
        ]
        connection = await provisioner._connect_admin_database()
        try:
            cursor = await connection.execute("SELECT count(*) FROM pg_database WHERE datname = %s", (missing,))
            assert (await cursor.fetchone())[0] == 0
        finally:
            await connection.close()
    finally:
        await close_database()
        if created:
            result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            assert result.database_dropped
