from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

import agentflow_core.app.endpoints.tenant_provisioning as tenant_provisioning_endpoint
from agentflow_core.app.endpoints.tenant_provisioning import (
    TenantDeprovisionRequest,
    TenantProvisionRequest,
    deprovision_tenant,
    get_tenant_provisioning_status,
    provision_tenant,
)
from agentflow_core.database.tenant_provisioning import TenantDeprovisionResult
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef


def _machine_principal(*, tenant: str = "tenant-a", scopes: list[str] | None = None, kind="service"):
    return AuthenticatedPrincipal(
        identity=PrincipalRef(subject="m2m|client", provider="auth0", issuer="https://issuer.test/", kind=kind),
        tenant_name=tenant,
        token_scopes=tuple(["agentflow:admin", "agentflow:tenants:provision"] if scopes is None else scopes),
    )


async def test_provision_tenant_calls_existing_provisioner(monkeypatch):
    monkeypatch.setattr(tenant_provisioning_endpoint.settings, "AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED", False)
    provision_mock = AsyncMock(
        return_value={
            "tenant": "tenant-a",
            "database_created": True,
            "migrations_run": True,
            "data_seeded": True,
            "s3_bucket": "contoso-dev-tenant-a-pipeline",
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
        prefer="respond-async",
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
    assert response.s3_bucket == "contoso-dev-tenant-a-pipeline"
    assert response.s3_bucket_created is True
    assert response.errors == []


@pytest.mark.parametrize("ready", [False, True])
async def test_get_tenant_provisioning_status_distinguishes_existing_database_from_ready_tenant(monkeypatch, ready):
    database_exists_mock = AsyncMock(return_value=(True, ready))

    class FakeProvisioner:
        provisioning_status = database_exists_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    response = await get_tenant_provisioning_status(
        "tenant-a",
        current_principal=_machine_principal(),
    )

    database_exists_mock.assert_awaited_once_with("tenant-a")
    assert response.tenant == "tenant-a"
    assert response.database_exists is True
    assert response.provisioned is ready


async def test_get_tenant_provisioning_status_reports_missing_database(monkeypatch):
    database_exists_mock = AsyncMock(return_value=(False, False))

    class FakeProvisioner:
        provisioning_status = database_exists_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    response = await get_tenant_provisioning_status(
        "tenant-a",
        current_principal=_machine_principal(),
    )

    assert response.tenant == "tenant-a"
    assert response.database_exists is False
    assert response.provisioned is False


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


def _internal_client(principal: AuthenticatedPrincipal):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.middleware.auth import get_current_principal

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(tenant_provisioning_endpoint.internal_router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def test_provision_tenant_rejects_unscoped_machine_principal(monkeypatch):
    provisioner = AsyncMock()
    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", provisioner)
    response = _internal_client(_machine_principal(scopes=["agentflow:admin"])).post(
        "/internal/tenants/tenant-a/provision", json={}
    )

    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"
    assert response.json()["message"] == "Machine token is missing required scope: agentflow:tenants:provision"
    provisioner.assert_not_called()


async def test_provision_tenant_rejects_cross_tenant_target():
    with pytest.raises(HTTPException) as exc:
        await provision_tenant(
            "tenant-b",
            TenantProvisionRequest(),
            current_principal=_machine_principal(tenant="tenant-a"),
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Tenant provisioning target must match the authenticated tenant."


async def test_get_tenant_provisioning_status_rejects_cross_tenant_target():
    with pytest.raises(HTTPException) as exc:
        await get_tenant_provisioning_status(
            "tenant-b",
            current_principal=_machine_principal(tenant="tenant-a"),
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Tenant provisioning status target must match the authenticated tenant."


async def test_get_tenant_provisioning_status_rejects_unscoped_machine_principal():
    with pytest.raises(HTTPException) as exc:
        await get_tenant_provisioning_status(
            "tenant-a",
            current_principal=_machine_principal(scopes=[]),
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Machine token is missing required scope: agentflow:tenants:provision"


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


async def test_get_tenant_provisioning_status_returns_bad_request_for_invalid_tenant(monkeypatch):
    database_exists_mock = AsyncMock(side_effect=ValueError("Invalid tenant name"))

    class FakeProvisioner:
        provisioning_status = database_exists_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    with pytest.raises(HTTPException) as exc:
        await get_tenant_provisioning_status(
            "bad tenant",
            current_principal=_machine_principal(tenant="bad tenant"),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid tenant name"


async def test_deprovision_tenant_reports_database_and_s3_deletion(monkeypatch):
    deprovision_mock = AsyncMock(
        return_value=TenantDeprovisionResult(
            tenant="tenant-a",
            database_dropped=True,
            s3_bucket="contoso-dev-tenant-a-pipeline",
            s3_bucket_deleted=True,
        )
    )

    class FakeProvisioner:
        deprovision_tenant = deprovision_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    response = await deprovision_tenant(
        "tenant-a",
        TenantDeprovisionRequest(confirm_tenant="tenant-a", force=True),
        current_principal=_machine_principal(scopes=["agentflow:tenants:deprovision"]),
    )

    deprovision_mock.assert_awaited_once_with(tenant="tenant-a", force=True)
    assert response.tenant == "tenant-a"
    assert response.database_dropped is True
    assert response.s3_bucket == "contoso-dev-tenant-a-pipeline"
    assert response.s3_bucket_deleted is True


async def test_deprovision_tenant_returns_success_for_orphan_bucket_cleanup(monkeypatch):
    deprovision_mock = AsyncMock(
        return_value=TenantDeprovisionResult(
            tenant="tenant-a",
            database_dropped=False,
            s3_bucket="contoso-dev-tenant-a-pipeline",
            s3_bucket_deleted=True,
        )
    )

    class FakeProvisioner:
        deprovision_tenant = deprovision_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    response = await deprovision_tenant(
        "tenant-a",
        TenantDeprovisionRequest(confirm_tenant="tenant-a"),
        current_principal=_machine_principal(scopes=["agentflow:tenants:deprovision"]),
    )

    assert response.database_dropped is False
    assert response.s3_bucket_deleted is True


async def test_deprovision_tenant_returns_existing_not_found_contract_when_nothing_exists(monkeypatch):
    deprovision_mock = AsyncMock(
        return_value=TenantDeprovisionResult(
            tenant="tenant-a",
            database_dropped=False,
            s3_bucket="contoso-dev-tenant-a-pipeline",
            s3_bucket_deleted=False,
        )
    )

    class FakeProvisioner:
        deprovision_tenant = deprovision_mock

    monkeypatch.setattr(tenant_provisioning_endpoint, "TenantProvisioner", FakeProvisioner)

    with pytest.raises(HTTPException) as exc:
        await deprovision_tenant(
            "tenant-a",
            TenantDeprovisionRequest(confirm_tenant="tenant-a"),
            current_principal=_machine_principal(scopes=["agentflow:tenants:deprovision"]),
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Tenant database not found"


@pytest.mark.parametrize("kind", ["human", "service"])
def test_tenant_admin_cannot_deprovision_tenant(monkeypatch, kind):
    deprovision = AsyncMock()
    monkeypatch.setattr(
        tenant_provisioning_endpoint, "TenantProvisioner", lambda: SimpleNamespace(deprovision_tenant=deprovision)
    )
    response = _internal_client(_machine_principal(kind=kind)).request(
        "DELETE", "/internal/tenants/tenant-a", json={"confirm_tenant": "tenant-a"}
    )
    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"
    deprovision.assert_not_awaited()


def test_tenant_lifecycle_writes_are_mounted_only_on_the_internal_router():
    from fastapi.routing import APIRoute

    from agentflow_core.app.asgi import app

    assert {
        (route.path, method)
        for route in app.routes
        if isinstance(route, APIRoute)
        and route.endpoint in {provision_tenant, deprovision_tenant, get_tenant_provisioning_status}
        for method in route.methods
    } == {
        ("/internal/tenants/{tenant}/provision", "POST"),
        ("/internal/tenants/{tenant}", "DELETE"),
        ("/api/v1/tenants/{tenant}/provisioning-status", "GET"),
    }
