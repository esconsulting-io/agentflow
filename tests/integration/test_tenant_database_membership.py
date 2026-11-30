"""Only an explicitly adopted, migrated database may enter the worker roster."""

import os

import pytest
from sqlalchemy.engine import make_url

from framework.tenant_discovery import (
    discover_tenants_from_postgres,
    register_migrated_tenant,
    resolve_business_tenants,
)


@pytest.mark.integration
def test_catalog_requires_positive_membership_and_workers_exclude_readiness(owned_tenant, disposable_processing_tenant):
    # Read the cluster catalog via our own session database, respecting the test connection guard.
    env = dict(os.environ)
    env.pop("TENANT", None)
    env.pop("TENANT_NAMES", None)
    env.pop("TENANT_DATABASES", None)
    env["POSTGRES_ADMIN_DB"] = make_url(env["DATABASE_URL"]).database
    assert owned_tenant not in discover_tenants_from_postgres(env)

    register_migrated_tenant(owned_tenant, env)
    members = discover_tenants_from_postgres(env)
    assert owned_tenant in members
    assert disposable_processing_tenant not in members

    assert owned_tenant in resolve_business_tenants(env)
    assert owned_tenant not in resolve_business_tenants({**env, "DB_HEALTHCHECK_DATABASE": owned_tenant})


@pytest.mark.integration
def test_migrating_missing_explicit_tenant_fails_without_creating_database():
    import uuid

    import psycopg

    from scripts.migrate_tenants import run_tenant_migration

    tenant = f"missing-{uuid.uuid4().hex}"
    env = {**os.environ, "TENANT": tenant}
    assert not run_tenant_migration(tenant, env)
    url = make_url(env["DATABASE_URL"]).set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT FROM pg_database WHERE datname=%s", (tenant,)).fetchone() is None


@pytest.mark.integration
async def test_fleet_readiness_and_cold_admission_check_the_selected_tenant(processing_tenant, monkeypatch):
    from dataclasses import replace

    from framework.database import schema_readiness
    from framework.database.connection import get_database
    from framework.database.errors import TenantSchemaNotReady
    from framework.extensions.migrations import MigrationPlan, build_migration_plan

    db = await get_database()
    env = dict(os.environ)
    env.pop("TENANT", None)
    env["TENANT_NAMES"] = processing_tenant
    env["POSTGRES_ADMIN_DB"] = make_url(env["DATABASE_URL"]).database
    plan = build_migration_plan()
    async with db.async_session_factory() as session:
        assert not await schema_readiness.fleet_migrations_current(session, plan, env)
        register_migrated_tenant(processing_tenant, env)
        assert await schema_readiness.fleet_migrations_current(session, plan, env)
        missing = {**env, "TENANT_NAMES": f"{processing_tenant},missing-migration-fixture"}
        assert not await schema_readiness.fleet_migrations_current(session, plan, missing)
        # Model a newly deployed image that requires a revision beyond the installed one.
        core = replace(
            plan.targets[0], head="next_release", known_revisions=plan.targets[0].known_revisions | {"next_release"}
        )
        later_release = MigrationPlan(targets=(core, *plan.targets[1:]))
        assert not await schema_readiness.fleet_migrations_current(session, later_release, env)

    monkeypatch.setattr(schema_readiness, "uses_fleet_readiness", lambda: True)
    await schema_readiness.require_tenant_schema(db)
    monkeypatch.setattr(schema_readiness, "build_migration_plan", lambda: later_release)
    with pytest.raises(TenantSchemaNotReady):
        await schema_readiness.require_tenant_schema(db)
