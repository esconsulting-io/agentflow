"""New-tenant model selection and saved choices survive real provisioning.

One parametrization creates an empty database and runs the whole migration plan in a cold process. Everywhere else a
new database starts as a copy of the migrated template and the migration process is forked after its imports: it still
connects to the tenant the provisioner names and finds the plan applied. Model selection starts after that.
"""

import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock
import uuid

import asyncpg
import pytest
import pytest_asyncio

from framework.database.connection import close_database, get_current_tenant, tenant_context
from framework.database.tenant_provisioning import TenantProvisioner
from framework.database.tenant_provisioning_state import catalog_settings, read_receipt
from framework.llm import model_registry
from framework.llm.model_registry import get_default_enabled_model_ids
from tests.fixtures.fast_child import create_fast_child
from tests.fixtures.session_database import clone_migrated_tenant

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def provisioning_databases():
    if not os.getenv("DATABASE_URL"):
        pytest.fail("DATABASE_URL must point to disposable PostgreSQL")
    provisioner = TenantProvisioner()
    tenants = [f"model-defaults-test-{uuid.uuid4().hex[:12]}" for _ in range(2)]
    try:
        yield provisioner, tenants
    finally:
        await close_database()
        for tenant in tenants:
            await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)


@pytest.fixture
def migrated_databases(provisioning_databases, monkeypatch):
    """Create new databases already migrated, and fork the provisioner's migration process."""
    provisioner, _ = provisioning_databases
    server_url = os.environ["DATABASE_URL"]
    start_process = asyncio.create_subprocess_exec

    async def create_database(tenant):
        if await provisioner.database_exists(tenant):
            return False
        # The test may have pointed the runtime's DATABASE_URL elsewhere; the template is on the provisioner's server.
        with pytest.MonkeyPatch.context() as environment:
            environment.setenv("DATABASE_URL", server_url)
            await clone_migrated_tenant(tenant)
        return True

    async def start_migration(program, *argv, **options):
        if (program, argv) != (sys.executable, ("scripts/db_migrate.py", "--migrations-only")):
            return await start_process(program, *argv, **options)
        return await create_fast_child(*argv, warm=False, **options)

    monkeypatch.setattr(provisioner, "create_database", create_database)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start_migration)


async def connect(provisioner, tenant):
    return await asyncpg.connect(
        provisioner._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)
    )


async def selection(provisioner, tenant):
    connection = await connect(provisioner, tenant)
    try:
        row = await connection.fetchrow(
            "SELECT llm_enabled_models, llm_helper_models, llm_enabled_embedding_models, "
            "default_image_generation_model FROM tenant_config"
        )
        return {
            key: value if key == "default_image_generation_model" else json.loads(value) for key, value in row.items()
        }
    finally:
        await connection.close()


async def test_provisioning_receipt_resumes_partial_work_without_resetting_saved_choices(
    provisioning_databases, migrated_databases, monkeypatch
):
    """Worker cancellation/failure remains unready; retry completes without replacing saved models."""
    provisioner, (tenant, admin_target) = provisioning_databases
    # The maintenance database is owned by this fixture, and empty; no installation databases are mutated.
    await TenantProvisioner().create_database(admin_target)
    original_admin = provisioner.admin_database
    provisioner.admin_database = admin_target
    try:
        with pytest.raises(ValueError, match="^Infrastructure databases cannot be tenant lifecycle targets$"):
            await provisioner.provision_tenant(admin_target, provision_s3_bucket=False)
        with pytest.raises(ValueError, match="^Infrastructure databases cannot be tenant lifecycle targets$"):
            await provisioner.deprovision_tenant(admin_target, force=True, deprovision_s3_bucket=False)
        assert await provisioner.database_exists(admin_target) is True
        connection = await provisioner._connect_admin_database()
        try:
            catalog = await catalog_settings(connection, admin_target)
            assert catalog is not None and catalog.membership is None and catalog.provisioning is None
            cursor = await connection.execute("SELECT to_regclass('public.alembic_version') IS NULL")
            assert await cursor.fetchone() == (True,)
        finally:
            await connection.close()
    finally:
        provisioner.admin_database = original_admin
    entered = asyncio.Event()

    async def storage(_tenant):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(provisioner, "provision_s3_bucket", storage)
    attempt = asyncio.create_task(provisioner.provision_tenant(tenant))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        assert await provisioner.provisioning_status(tenant) == (True, False)
        with pytest.raises(RuntimeError, match="already in progress"):
            await provisioner.provision_tenant(tenant)
    finally:
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
    assert attempt.cancelled()

    connection = await provisioner._connect_admin_database()
    try:
        assert read_receipt(await catalog_settings(connection, tenant)) == {
            "version": 1,
            "phase": "storage",
            "model_defaults_pending": True,
        }
    finally:
        await connection.close()

    # A worker can fail after the one-time defaults commit but before bootstrap.
    seed = AsyncMock(side_effect=RuntimeError("synthetic worker stopped"))
    monkeypatch.setattr(provisioner, "seed_default_data", seed)
    with pytest.raises(RuntimeError, match="synthetic worker stopped"):
        await provisioner.provision_tenant(tenant, provision_s3_bucket=False)
    assert await provisioner.provisioning_status(tenant) == (True, False)
    assert (await selection(provisioner, tenant))["llm_enabled_models"] == list(get_default_enabled_model_ids())
    connection = await connect(provisioner, tenant)
    try:
        await connection.execute("UPDATE tenant_config SET llm_enabled_models = '[\"openai/gpt-5.5-pro\"]'::jsonb")
    finally:
        await connection.close()
    saved = await selection(provisioner, tenant)
    seed.side_effect = None
    from framework.database.tenant_provisioning_jobs import (
        enqueue_provisioning,
        process_provisioning_page,
        provisioning_operation_status,
    )

    accepted = await enqueue_provisioning(
        provisioner,
        tenant,
        {
            "run_migrations": True,
            "seed_data": True,
            "provision_s3_bucket": False,
        },
    )
    await process_provisioning_page(provisioner, after=tenant[:-1], limit=1)
    status = await provisioning_operation_status(provisioner, tenant)
    assert status["operation_id"] == accepted["operation_id"] and status["status"] == "completed"
    result = status["result"]
    assert result["database_created"] is False
    assert result["data_seeded"] is True
    assert await selection(provisioner, tenant) == saved
    assert await provisioner.provisioning_status(tenant) == (True, True)

    # Membership receipts from pre-journal installations remain valid.
    connection = await provisioner._connect_admin_database()
    try:
        from dataclasses import replace

        from framework.database.tenant_catalog import comment_statement

        catalog = await catalog_settings(connection, tenant)
        await connection.execute(comment_statement(replace(catalog, provisioning=None)))
    finally:
        await connection.close()
    assert await provisioner.provisioning_status(tenant) == (True, True)


@pytest.mark.parametrize("runtime_database_url", [None, "postgresql+asyncpg://other:other@127.0.0.1:1/unrelated"])
async def test_new_tenant_uses_current_defaults_and_reprovision_preserves_saved_selection(
    provisioning_databases, request, monkeypatch, runtime_database_url
):
    provisioner, (new_tenant, existing_tenant) = provisioning_databases
    await clone_migrated_tenant(existing_tenant)
    if runtime_database_url is None:
        request.getfixturevalue("migrated_databases")
    # The provisioner's resolved server remains authoritative, including when
    # runtime connection settings are absent or belong to another deployment.
    if runtime_database_url is None:
        monkeypatch.delenv("DATABASE_URL")
    else:
        monkeypatch.setenv("DATABASE_URL", runtime_database_url)
    existing_before = await selection(provisioner, existing_tenant)

    async with tenant_context(existing_tenant):
        result = await provisioner.provision_tenant(new_tenant, seed_data=False, provision_s3_bucket=False)
        assert get_current_tenant() == existing_tenant
    assert result["database_created"] is True
    assert result["migrations_run"] is True
    assert result["data_seeded"] is False
    defaults = await selection(provisioner, new_tenant)
    assert defaults["llm_enabled_models"] == list(get_default_enabled_model_ids())
    # The current catalog defaults enable no image model, so a new workspace has no default image model.
    assert defaults["default_image_generation_model"] is None
    assert {
        "openai/gpt-6-astra",
        "openai/gpt-6.1-sol",
        "openai/gpt-6-luna",
        "openai/gpt-6.2-astra",
        "openai/gpt-6.2-sol",
        "openai/gpt-6.1-terra",
        "anthropic/claude-fable-5-1",
        "anthropic/claude-fable-5-2",
        "anthropic/claude-opus-5-5",
        "anthropic/claude-sonnet-5-5",
        "anthropic/claude-haiku-5-5",
        "gemini/gemini-3.8-flash",
        "gemini/gemini-3.5-flash-lite",
        "xai/grok-4.7",
    } <= set(defaults["llm_enabled_models"])
    assert {
        "openai/gpt-5.5-pro",
        "anthropic/claude-fable-5",
    }.isdisjoint(defaults["llm_enabled_models"])
    assert defaults["llm_helper_models"] == existing_before["llm_helper_models"]
    assert defaults["llm_enabled_embedding_models"] == existing_before["llm_enabled_embedding_models"]
    assert await selection(provisioner, existing_tenant) == existing_before

    connection = await connect(provisioner, new_tenant)
    try:
        await connection.execute("UPDATE tenant_config SET llm_enabled_models = $1::jsonb", '["openai/gpt-5.5-pro"]')
    finally:
        await connection.close()
    saved = await selection(provisioner, new_tenant)
    for tenant in (new_tenant, existing_tenant):
        repeated = await provisioner.provision_tenant(tenant, seed_data=False, provision_s3_bucket=False)
        assert repeated["database_created"] is False
    assert await selection(provisioner, new_tenant) == saved
    assert await selection(provisioner, existing_tenant) == existing_before


async def test_model_initialization_failure_stops_provisioning(provisioning_databases, migrated_databases, monkeypatch):
    provisioner, (tenant, _) = provisioning_databases
    migrate = provisioner.run_migrations

    async def migrate_without_configuration(name):
        await migrate(name)
        connection = await connect(provisioner, name)
        try:
            await connection.execute("DELETE FROM tenant_config")
        finally:
            await connection.close()

    seed = AsyncMock()
    monkeypatch.setattr(provisioner, "run_migrations", migrate_without_configuration)
    monkeypatch.setattr(provisioner, "seed_default_data", seed)
    with pytest.raises(RuntimeError, match="Tenant configuration row is missing"):
        await provisioner.provision_tenant(tenant, provision_s3_bucket=False)
    seed.assert_not_awaited()
    assert get_current_tenant() is None


async def test_new_tenant_default_image_model_is_the_first_image_model_the_catalog_defaults_enable(
    provisioning_databases, migrated_databases, monkeypatch
):
    """Fails when provisioning leaves a new workspace without a default image model although the catalog defaults
    enable an image model, or picks one other than the first enabled image model in catalog order."""
    provisioner, (tenant, _) = provisioning_databases
    catalog_defaults = get_default_enabled_model_ids()
    gemini_image, *openai_images = model_registry.get_image_generation_model_ids()
    enabled = (*catalog_defaults, *openai_images, gemini_image)
    monkeypatch.setattr(model_registry, "get_default_enabled_model_ids", lambda: enabled)
    monkeypatch.setattr("framework.bootstrap.provisioning.get_default_enabled_model_ids", lambda: enabled)

    await provisioner.provision_tenant(tenant, seed_data=False, provision_s3_bucket=False)

    saved = await selection(provisioner, tenant)
    assert saved["llm_enabled_models"] == [*catalog_defaults, *openai_images, gemini_image]
    assert saved["default_image_generation_model"] == gemini_image
