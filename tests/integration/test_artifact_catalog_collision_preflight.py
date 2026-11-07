"""Private catalog definitions cannot be shadowed unnoticed by a code-default rollout."""

import uuid

import pytest
import sqlalchemy as sa

from framework.artifacts.defaults import load_artifact_defaults
from framework.database.connection import close_database, get_database, tenant_context
from framework.database.migration_models import ArtifactModel
from framework.database.tenant_provisioning import TenantProvisioner
from scripts.audit_artifact_catalog_collisions import audit_catalogs, audit_tenant

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_private_archived_collision_is_reported_without_catalog_writes():
    tenant = "catalog-preflight-" + uuid.uuid4().hex[:12]
    missing = "missing-preflight-" + uuid.uuid4().hex[:12]
    provisioner = TenantProvisioner()
    created = False
    try:
        created = await provisioner.create_database(tenant)
        assert created
        defaults = load_artifact_defaults(strict=True)
        selected = {default.name: default for default in defaults}
        line = selected["line_chart"]
        metric = selected["metric"]
        custom_id = uuid.uuid4()
        async with tenant_context(tenant):
            database = await get_database()
            async with database.engine.begin() as connection:
                await connection.run_sync(ArtifactModel.__table__.create)
            async with database.async_session_factory() as session:
                session.add_all(
                    [
                        ArtifactModel(
                            id=custom_id,
                            name=line.name,
                            description="Private customer chart",
                            body="Private teaching must not appear in the report",
                            label="Private chart",
                            created_by_user_id="catalog-owner",
                            owner_scope={"provider": "fixture", "scope_type": "user", "scope_id": "catalog-owner"},
                            available=False,
                            is_active=False,
                        ),
                        ArtifactModel(
                            id=uuid.UUID(metric.id), name=metric.name, description="Matching default", label="Metric"
                        ),
                    ]
                )
                await session.commit()
            async with database.async_session_factory() as session:
                before = (await session.execute(sa.text("SELECT row_to_json(a) FROM artifacts a ORDER BY id"))).all()
            read_only = []

            def observe(connection, cursor, statement, parameters, context, executemany):
                if "JOIN unnest" in statement:
                    cursor.execute("SHOW transaction_read_only")
                    read_only.append(cursor.fetchone()[0])

            sa.event.listen(database.engine.sync_engine, "before_cursor_execute", observe)
            try:
                report = await audit_tenant(tenant, defaults)
            finally:
                sa.event.remove(database.engine.sync_engine, "before_cursor_execute", observe)
            assert report == {
                "tenant": tenant,
                "collisions": [{"name": line.name, "existing_id": str(custom_id), "default_id": line.id}],
                "error": None,
            }
            assert read_only == ["on"]
            async with database.async_session_factory() as session:
                after = (await session.execute(sa.text("SELECT row_to_json(a) FROM artifacts a ORDER BY id"))).all()
                assert after == before
                await session.execute(sa.delete(ArtifactModel).where(ArtifactModel.id == custom_id))
                await session.commit()
            assert await audit_tenant(tenant, defaults) == {"tenant": tenant, "collisions": [], "error": None}
            async with database.async_session_factory() as session:
                assert (await session.execute(sa.select(ArtifactModel.id))).scalars().all() == [uuid.UUID(metric.id)]
        # An absent tenant is an explicit read failure, never provisioned by the audit.
        assert await audit_catalogs([missing], defaults) == [
            {"tenant": missing, "collisions": [], "error": "catalog_read_failed"}
        ]
        import asyncpg

        admin_url = provisioner._build_connection_url(
            provisioner.admin_database, drivername="postgresql"
        ).render_as_string(hide_password=False)
        connection = await asyncpg.connect(admin_url)
        try:
            assert await connection.fetchval("SELECT count(*) FROM pg_database WHERE datname = $1", missing) == 0
        finally:
            await connection.close()
    finally:
        await close_database()
        if created:
            result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            assert result.database_dropped
