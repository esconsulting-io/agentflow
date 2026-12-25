"""Only an explicitly adopted, migrated database may enter the worker roster."""

import contextlib
from dataclasses import replace
import json
import os
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest
from sqlalchemy.engine import make_url

from agentflow_core.database.tenant_catalog import CATALOG_QUERY, TenantCatalogError, catalog_lock_key, read_catalog
from agentflow_core.tenant_discovery import (
    discover_tenants_from_postgres,
    register_migrated_tenant,
    resolve_business_tenants,
)


@pytest.fixture
def database_owner(owned_tenant):
    """A real LOGIN database owner, without superuser or cluster-management privileges."""
    role = f"catalog_owner_{uuid4().hex[:12]}"
    password = uuid4().hex
    admin_url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql").render_as_string(hide_password=False)
    tenant_url = make_url(admin_url).set(database=owned_tenant)
    from agentflow_core.extensions.migrations import build_migration_plan

    schemas = [target.version_table_schema or "public" for target in build_migration_plan().targets]
    with psycopg.connect(admin_url, autocommit=True) as admin:
        original_owner = admin.execute(
            "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=%s", (owned_tenant,)
        ).fetchone()[0]
        admin.execute(
            sql.SQL(
                "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
            ).format(sql.Identifier(role), sql.Literal(password))
        )
        try:
            admin.execute(
                sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(owned_tenant), sql.Identifier(role))
            )
            with psycopg.connect(tenant_url.render_as_string(hide_password=False), autocommit=True) as tenant_admin:
                for schema in schemas:
                    tenant_admin.execute(
                        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema), sql.Identifier(role))
                    )
                    tenant_admin.execute(
                        sql.SQL("GRANT SELECT ON {}.alembic_version TO {}").format(
                            sql.Identifier(schema), sql.Identifier(role)
                        )
                    )
            owner_url = tenant_url.set(username=role, password=password).render_as_string(hide_password=False)
            with psycopg.connect(owner_url) as owner:
                assert owner.execute("SELECT session_user, current_user").fetchone() == (role, role)
                assert owner.execute(
                    "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
                    "FROM pg_roles WHERE rolname=current_user"
                ).fetchone() == (False, False, False, False, False)
            yield owned_tenant, owner_url
        finally:
            admin.execute(
                sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                    sql.Identifier(owned_tenant), sql.Identifier(original_owner)
                )
            )
            with psycopg.connect(tenant_url.render_as_string(hide_password=False), autocommit=True) as tenant_admin:
                for schema in schemas:
                    tenant_admin.execute(
                        sql.SQL("REVOKE SELECT ON {}.alembic_version FROM {}").format(
                            sql.Identifier(schema), sql.Identifier(role)
                        )
                    )
                    tenant_admin.execute(
                        sql.SQL("REVOKE USAGE ON SCHEMA {} FROM {}").format(
                            sql.Identifier(schema), sql.Identifier(role)
                        )
                    )
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.mark.integration
def test_catalog_requires_positive_membership_and_workers_exclude_readiness(
    database_owner, disposable_processing_tenant, monkeypatch
):
    from agentflow_core.database import tenant_registration

    owned_tenant, owner_url = database_owner
    # Read the cluster catalog via our own session database, respecting the test connection guard.
    env = dict(os.environ)
    env.pop("TENANT", None)
    env.pop("TENANT_NAMES", None)
    env.pop("TENANT_DATABASES", None)
    env["POSTGRES_ADMIN_DB"] = make_url(env["DATABASE_URL"]).database
    assert owned_tenant not in discover_tenants_from_postgres(env)

    human = "Operator note: naïve 'quoted' \\ path\r\nKeep these bytes.  "
    with psycopg.connect(owner_url, autocommit=True) as owner:
        owner.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(owned_tenant), sql.Literal(human)))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            owner.execute(
                sql.SQL("ALTER DATABASE {} SET agentflow.migration_heads TO '{{}}'").format(
                    sql.Identifier(owned_tenant)
                )
            )
    plan = tenant_registration.build_migration_plan()
    later = replace(plan, targets=(replace(plan.targets[0], head="next_release"), *plan.targets[1:]))
    with monkeypatch.context() as context:
        context.setattr(tenant_registration, "build_migration_plan", lambda: later)
        with pytest.raises(RuntimeError, match="requires the current Core and extension migrations"):
            register_migrated_tenant(owned_tenant, env, database_url=owner_url)
    with psycopg.connect(owner_url) as owner:
        assert owner.execute(CATALOG_QUERY + " AND d.datname=%s", (owned_tenant,)).fetchone()[2] == human

    register_migrated_tenant(owned_tenant, env, database_url=owner_url)
    with psycopg.connect(owner_url) as owner:
        first = owner.execute(CATALOG_QUERY + " AND d.datname=%s", (owned_tenant,)).fetchone()
        catalog = read_catalog(*first)
        assert catalog.human_comment.encode() == human.encode()
        assert catalog.membership.heads == {target.target_id: target.head for target in plan.targets}
        assert first[1] == []
    register_migrated_tenant(owned_tenant, env, database_url=owner_url)
    with psycopg.connect(owner_url) as owner:
        assert owner.execute(CATALOG_QUERY + " AND d.datname=%s", (owned_tenant,)).fetchone()[2] == first[2]
    members = discover_tenants_from_postgres(env)
    assert owned_tenant in members
    assert disposable_processing_tenant not in members

    assert owned_tenant in resolve_business_tenants(env)
    assert owned_tenant not in resolve_business_tenants({**env, "DB_HEALTHCHECK_DATABASE": owned_tenant})


@pytest.mark.integration
async def test_legacy_membership_cutover_preserves_comments_and_refuses_later_legacy_writers(owned_tenant):
    from agentflow_core.database.tenant_provisioning_state import catalog_settings, read_receipt, write_receipt
    from agentflow_core.extensions.migrations import build_migration_plan

    env = {key: value for key, value in os.environ.items() if key not in {"TENANT", "TENANT_NAMES", "TENANT_DATABASES"}}
    env["POSTGRES_ADMIN_DB"] = make_url(env["DATABASE_URL"]).database
    url = (
        make_url(env["DATABASE_URL"])
        .set(drivername="postgresql", database=owned_tenant)
        .render_as_string(hide_password=False)
    )
    heads = {target.target_id: target.head for target in build_migration_plan().targets}
    legacy_heads = dict.fromkeys(heads, "previous_release")
    receipt = {"version": 1, "phase": "storage", "model_defaults_pending": False}
    # One transaction: half of the legacy settings is invalid, and tests on other workers scan every database.
    with psycopg.connect(url) as owner:
        owner.execute(
            sql.SQL("ALTER DATABASE {} SET agentflow.tenant TO {}").format(
                sql.Identifier(owned_tenant), sql.Literal(owned_tenant)
            )
        )
        owner.execute(
            sql.SQL("ALTER DATABASE {} SET agentflow.migration_heads TO {}").format(
                sql.Identifier(owned_tenant), sql.Literal(json.dumps(legacy_heads))
            )
        )
        owner.execute(
            sql.SQL("ALTER DATABASE {} SET agentflow.provisioning TO {}").format(
                sql.Identifier(owned_tenant), sql.Literal(json.dumps(receipt))
            )
        )
        owner.execute(
            sql.SQL("COMMENT ON DATABASE {} IS 'Existing operator note'").format(sql.Identifier(owned_tenant))
        )
    assert owned_tenant in discover_tenants_from_postgres(env)
    register_migrated_tenant(owned_tenant, env)
    with psycopg.connect(url, autocommit=True) as owner:
        row = owner.execute(CATALOG_QUERY + " AND d.datname=%s", (owned_tenant,)).fetchone()
        assert read_catalog(*row).human_comment == "Existing operator note"
        assert read_catalog(*row).membership.heads == heads
        assert read_receipt(read_catalog(*row)) == receipt
    connection = await psycopg.AsyncConnection.connect(url, autocommit=True)
    try:
        completed = {**receipt, "phase": "complete"}
        await write_receipt(connection, owned_tenant, completed)
        assert read_receipt(await catalog_settings(connection, owned_tenant)) == completed
    finally:
        await connection.close()
    # Never committed, so only the scan on this connection meets the invalid metadata.
    with psycopg.connect(url) as owner:

        def scan():
            return discover_tenants_from_postgres(env, lambda _url: contextlib.nullcontext(owner))

        assert owned_tenant in scan()
        comment = owner.execute(CATALOG_QUERY + " AND d.datname=%s", (owned_tenant,)).fetchone()[2]
        for malformed in (
            comment.replace("[agentflow-catalog:v1]", "[agentflow-catalog:v2]"),
            comment.replace('"provisioning":', '"provisioning":null,"provisioning":'),
            comment.replace('"model_defaults_pending":false', '"model_defaults_pending":NaN'),
            comment.replace(f'"tenant":"{owned_tenant}"', '"tenant":"another-tenant"'),
        ):
            owner.execute(
                sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(owned_tenant), sql.Literal(malformed))
            )
            with pytest.raises(TenantCatalogError):
                scan()
        owner.execute(
            sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(owned_tenant), sql.Literal(comment))
        )
        assert owned_tenant in scan()
        owner.execute(
            sql.SQL("ALTER DATABASE {} SET agentflow.migration_heads TO {}").format(
                sql.Identifier(owned_tenant), sql.Literal(json.dumps(dict.fromkeys(heads, "old_writer_changed_head")))
            )
        )
        with pytest.raises(TenantCatalogError):
            scan()
        owner.rollback()


@pytest.mark.integration
async def test_registration_waits_for_catalog_writer_and_preserves_provisioning_receipt(database_owner, monkeypatch):
    import asyncio

    from agentflow_core.database.tenant_provisioning import TenantProvisioner
    from agentflow_core.database.tenant_provisioning_state import catalog_settings, read_receipt

    tenant, url = database_owner
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("POSTGRES_USER", make_url(url).username)
    monkeypatch.setenv("POSTGRES_PASSWORD", make_url(url).password)
    provisioner = TenantProvisioner()
    storage_entered, release_storage = asyncio.Event(), asyncio.Event()

    async def storage(_tenant):
        storage_entered.set()
        await release_storage.wait()
        return "owned-fixture-bucket", False

    monkeypatch.setattr(provisioner, "provision_s3_bucket", storage)
    connection = await psycopg.AsyncConnection.connect(url, autocommit=True)
    provision, registration = None, None
    try:
        async with connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(%s)", (catalog_lock_key(tenant),))
            provision = asyncio.create_task(provisioner.provision_tenant(tenant, run_migrations=False, seed_data=False))
            registration = asyncio.create_task(asyncio.to_thread(register_migrated_tenant, tenant, database_url=url))
            async with asyncio.timeout(10):
                while True:
                    cursor = await connection.execute(
                        "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted "
                        "AND database=(SELECT oid FROM pg_database WHERE datname=current_database())"
                    )
                    if (await cursor.fetchone())[0] == 2:
                        break
                    assert not storage_entered.is_set(), "Provisioning bypassed the tenant-database catalog lock"
                    for task in (provision, registration):
                        if task.done():
                            await task
                            pytest.fail("A catalog writer bypassed the tenant-database transaction lock")
                    await asyncio.sleep(0)
        await storage_entered.wait()
        release_storage.set()
        await asyncio.gather(provision, registration)
        catalog = await catalog_settings(connection, tenant)
        assert catalog.membership.tenant == tenant
        assert read_receipt(catalog) == {"version": 1, "phase": "complete", "model_defaults_pending": False}
        assert await provisioner.provisioning_status(tenant) == (True, True)
    finally:
        release_storage.set()
        await connection.close()
        await asyncio.gather(*(task for task in (provision, registration) if task is not None), return_exceptions=True)


@pytest.mark.integration
def test_migrating_missing_explicit_tenant_fails_without_creating_database():
    import uuid

    import psycopg

    from agentflow_core.scripts.migrate_tenants import run_tenant_migration

    tenant = f"missing-{uuid.uuid4().hex}"
    env = {**os.environ, "TENANT": tenant}
    assert not run_tenant_migration(tenant, env)
    url = make_url(env["DATABASE_URL"]).set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT FROM pg_database WHERE datname=%s", (tenant,)).fetchone() is None


@pytest.mark.integration
@pytest.mark.parametrize("roster_source", ["static", "extension"])
async def test_fleet_readiness_and_cold_admission_check_the_selected_tenant(
    processing_tenant, monkeypatch, roster_source
):
    from dataclasses import replace

    from agentflow_core.bootstrap import readiness
    from agentflow_core.database import schema_readiness
    from agentflow_core.database.connection import get_database
    from agentflow_core.database.errors import TenantSchemaNotReady
    from agentflow_core.extensions.migrations import MigrationPlan, build_migration_plan

    db = await get_database()
    env = dict(os.environ)
    env.pop("TENANT", None)
    env["TENANT_NAMES"] = processing_tenant
    roster = [processing_tenant]
    if roster_source == "extension":
        env.pop("TENANT_NAMES")
        env["AGENTFLOW_TENANT_DISCOVERY_PROVIDER"] = "installation:tenants"
        monkeypatch.setattr("agentflow_core.tenant_discovery.discover_extension_tenants", lambda _env: list(roster))
    env["POSTGRES_ADMIN_DB"] = make_url(env["DATABASE_URL"]).database
    plan = build_migration_plan()
    async with db.async_session_factory() as session:
        assert not await readiness.fleet_migrations_current(session, plan, env)
        register_migrated_tenant(processing_tenant, env)
        assert await readiness.fleet_migrations_current(session, plan, env)
        missing = {**env, "TENANT_NAMES": f"{processing_tenant},missing-migration-fixture"}
        if roster_source == "extension":
            missing.pop("TENANT_NAMES")
            roster.append("missing-migration-fixture")
        assert not await readiness.fleet_migrations_current(session, plan, missing)
        roster[:] = [processing_tenant]
        # Model a newly deployed image that requires a revision beyond the installed one.
        core = replace(
            plan.targets[0], head="next_release", known_revisions=plan.targets[0].known_revisions | {"next_release"}
        )
        later_release = MigrationPlan(targets=(core, *plan.targets[1:]))
        assert not await readiness.fleet_migrations_current(session, later_release, env)

    monkeypatch.setattr(schema_readiness, "uses_fleet_readiness", lambda: True)
    await schema_readiness.require_tenant_schema(db)
    monkeypatch.setattr(schema_readiness, "build_migration_plan", lambda: later_release)
    with pytest.raises(TenantSchemaNotReady):
        await schema_readiness.require_tenant_schema(db)
