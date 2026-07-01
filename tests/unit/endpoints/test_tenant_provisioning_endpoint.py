from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

import app.endpoints.tenant_provisioning as tenant_provisioning_endpoint
from app.endpoints.tenant_provisioning import (
    TenantProvisionRequest,
    get_tenant_provisioning_status,
    provision_tenant,
)

pytestmark = pytest.mark.unit


def _machine_principal(*, tenant: str = "tenant-a", scopes: list[str] | None = None):
    return SimpleNamespace(
        auth0_user_id="m2m|client",
        tenant_name=tenant,
        principal_type="machine",
        token_scopes=["agentflow:admin"] if scopes is None else scopes,
        raw_token=None,
    )


@pytest.mark.asyncio
async def test_provision_tenant_calls_existing_provisioner(monkeypatch):
    provision_mock = AsyncMock(
        return_value={
            "tenant": "tenant-a",
            "database_created": True,
            "migrations_run": True,
            "data_seeded": True,
            "s3_bucket": "syncly-dev-tenant-a-pipeline",
            "s3_bucket_created": True,
            "errors": [],
        }
    )

    class FakeProvisioner:
        provision_tenant = provision_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    response = await provision_tenant(
        "tenant-a",
        TenantProvisionRequest(run_migrations=True, seed_data=True, provision_s3_bucket=True),
        current_principal=_machine_principal(),
    )

    provision_mock.assert_awaited_once_with(
        tenant="tenant-a",
        run_migrations=True,
        seed_data=True,
        provision_s3_bucket=True,
    )
    assert response.tenant == "tenant-a"
    assert response.database_created is True
    assert response.migrations_run is True
    assert response.data_seeded is True
    assert response.s3_bucket == "syncly-dev-tenant-a-pipeline"
    assert response.s3_bucket_created is True
    assert response.errors == []


@pytest.mark.asyncio
async def test_get_tenant_provisioning_status_reports_existing_database(monkeypatch):
    database_exists_mock = AsyncMock(return_value=True)

    class FakeProvisioner:
        database_exists = database_exists_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    response = await get_tenant_provisioning_status(
        "tenant-a",
        current_principal=_machine_principal(),
    )

    database_exists_mock.assert_awaited_once_with("tenant-a")
    assert response.tenant == "tenant-a"
    assert response.database_exists is True
    assert response.provisioned is True


@pytest.mark.asyncio
async def test_get_tenant_provisioning_status_reports_missing_database(monkeypatch):
    database_exists_mock = AsyncMock(return_value=False)

    class FakeProvisioner:
        database_exists = database_exists_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    response = await get_tenant_provisioning_status(
        "tenant-a",
        current_principal=_machine_principal(),
    )

    assert response.tenant == "tenant-a"
    assert response.database_exists is False
    assert response.provisioned is False


@pytest.mark.asyncio
async def test_provision_tenant_uses_default_options(monkeypatch):
    provision_mock = AsyncMock(
        return_value={
            "tenant": "tenant-a",
            "database_created": False,
            "migrations_run": True,
            "data_seeded": True,
            "errors": [],
        }
    )

    class FakeProvisioner:
        provision_tenant = provision_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    await provision_tenant("tenant-a", TenantProvisionRequest(), current_principal=_machine_principal())

    provision_mock.assert_awaited_once_with(
        tenant="tenant-a",
        run_migrations=True,
        seed_data=True,
        provision_s3_bucket=True,
    )


@pytest.mark.asyncio
async def test_provision_tenant_passes_s3_skip_option(monkeypatch):
    provision_mock = AsyncMock(
        return_value={
            "tenant": "tenant-a",
            "database_created": False,
            "migrations_run": True,
            "data_seeded": True,
            "s3_bucket": None,
            "s3_bucket_created": False,
            "errors": [],
        }
    )

    class FakeProvisioner:
        provision_tenant = provision_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    await provision_tenant(
        "tenant-a",
        TenantProvisionRequest(provision_s3_bucket=False),
        current_principal=_machine_principal(),
    )

    provision_mock.assert_awaited_once_with(
        tenant="tenant-a",
        run_migrations=True,
        seed_data=True,
        provision_s3_bucket=False,
    )


@pytest.mark.asyncio
async def test_provision_tenant_rejects_unscoped_machine_principal():
    with pytest.raises(HTTPException) as exc:
        await provision_tenant(
            "tenant-a",
            TenantProvisionRequest(),
            current_principal=_machine_principal(scopes=[]),
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Tenant admin permission required for tenant provisioning."


@pytest.mark.asyncio
async def test_provision_tenant_rejects_cross_tenant_target():
    with pytest.raises(HTTPException) as exc:
        await provision_tenant(
            "tenant-b",
            TenantProvisionRequest(),
            current_principal=_machine_principal(tenant="tenant-a"),
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Tenant provisioning target must match the authenticated tenant."


@pytest.mark.asyncio
async def test_get_tenant_provisioning_status_allows_admin_to_check_mapped_tenant(monkeypatch):
    database_exists_mock = AsyncMock(return_value=True)

    class FakeProvisioner:
        database_exists = database_exists_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    response = await get_tenant_provisioning_status(
        "tenant-b",
        current_principal=_machine_principal(tenant="tenant-a"),
    )

    database_exists_mock.assert_awaited_once_with("tenant-b")
    assert response.tenant == "tenant-b"
    assert response.database_exists is True
    assert response.provisioned is True


@pytest.mark.asyncio
async def test_get_tenant_provisioning_status_rejects_unscoped_machine_principal():
    with pytest.raises(HTTPException) as exc:
        await get_tenant_provisioning_status(
            "tenant-a",
            current_principal=_machine_principal(scopes=[]),
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Tenant admin permission required for tenant provisioning status."


@pytest.mark.asyncio
async def test_provision_tenant_returns_bad_request_for_invalid_tenant(monkeypatch):
    provision_mock = AsyncMock(side_effect=ValueError("Invalid tenant name"))

    class FakeProvisioner:
        provision_tenant = provision_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    with pytest.raises(HTTPException) as exc:
        await provision_tenant(
            "bad tenant",
            TenantProvisionRequest(),
            current_principal=_machine_principal(tenant="bad tenant"),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid tenant name"


@pytest.mark.asyncio
async def test_get_tenant_provisioning_status_returns_bad_request_for_invalid_tenant(monkeypatch):
    database_exists_mock = AsyncMock(side_effect=ValueError("Invalid tenant name"))

    class FakeProvisioner:
        database_exists = database_exists_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    with pytest.raises(HTTPException) as exc:
        await get_tenant_provisioning_status(
            "bad tenant",
            current_principal=_machine_principal(tenant="bad tenant"),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid tenant name"
