from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

import app.endpoints.tenant_provisioning as tenant_provisioning_endpoint
from app.endpoints.tenant_provisioning import TenantProvisionRequest, provision_tenant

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
