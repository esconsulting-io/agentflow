"""New-tenant model selection and saved choices survive real provisioning."""

import json
import os
from unittest.mock import AsyncMock
import uuid

import asyncpg
import pytest
import pytest_asyncio

from framework.database.connection import close_database, get_current_tenant, tenant_context
from framework.database.tenant_provisioning import TenantProvisioner
from framework.llm import model_registry
from framework.llm.model_registry import get_default_enabled_model_ids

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


@pytest.mark.parametrize("runtime_database_url", [None, "postgresql+asyncpg://other:other@127.0.0.1:1/unrelated"])
async def test_new_tenant_uses_current_defaults_and_reprovision_preserves_saved_selection(
    provisioning_databases, monkeypatch, runtime_database_url
):
    provisioner, (new_tenant, existing_tenant) = provisioning_databases
    # The provisioner's resolved server remains authoritative, including when
    # runtime connection settings are absent or belong to another deployment.
    if runtime_database_url is None:
        monkeypatch.delenv("DATABASE_URL")
    else:
        monkeypatch.setenv("DATABASE_URL", runtime_database_url)
    await provisioner.create_database(existing_tenant)
    await provisioner.run_migrations(existing_tenant)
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


async def test_model_initialization_failure_stops_provisioning(provisioning_databases, monkeypatch):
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
    provisioning_databases, monkeypatch
):
    """Fails when provisioning leaves a new workspace without a default image model although the catalog defaults
    enable an image model, or picks one other than the first enabled image model in catalog order."""
    provisioner, (tenant, _) = provisioning_databases
    catalog_defaults = get_default_enabled_model_ids()
    gemini_image, openai_image = model_registry.get_image_generation_model_ids()
    monkeypatch.setattr(
        model_registry, "get_default_enabled_model_ids", lambda: (*catalog_defaults, openai_image, gemini_image)
    )

    await provisioner.provision_tenant(tenant, seed_data=False, provision_s3_bucket=False)

    saved = await selection(provisioner, tenant)
    assert saved["llm_enabled_models"] == [*catalog_defaults, openai_image, gemini_image]
    assert saved["default_image_generation_model"] == gemini_image
