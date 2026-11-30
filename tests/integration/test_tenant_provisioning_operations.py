"""Durable async operator acceptance, bounded catalog discovery and cooperative lifecycle ownership."""

import asyncio
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.endpoints import tenant_provisioning as endpoint
from app.endpoints.tenant_provisioning import internal_router, router
from app.middleware.auth0_middleware import get_current_principal
from config.settings import settings
from framework.database import tenant_provisioning_jobs as jobs
from framework.database.tenant_provisioning import TenantProvisioner
from framework.database.tenant_provisioning_state import ProvisioningBusy
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


async def test_async_operator_acceptance_retry_and_multiple_workers_use_only_durable_catalog_receipts(
    requires_database, monkeypatch
):
    prefix = f"provision-async-test-{uuid4().hex[:12]}"
    tenant, second = prefix + "a", prefix + "b"
    provisioner = TenantProvisioner()
    principal = [
        authenticated_principal_fixture(
            user_id="operator",
            principal_type="machine",
            tenant_name=tenant,
            token_scopes=("agentflow:tenants:provision",),
        )
    ]
    app = FastAPI()
    app.include_router(internal_router)
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = lambda: principal[0]
    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED", True)
    calls, connections = [], []
    entered, release = asyncio.Event(), asyncio.Event()
    original_connect = TenantProvisioner._connect_admin_database

    async def counted_connect(self):
        connections.append(self.admin_database)
        return await original_connect(self)

    async def storage(self, target):
        calls.append(target)
        if len(calls) == 1:
            raise RuntimeError("Synthetic storage failure")
        entered.set()
        await release.wait()
        return "fixture-bucket", True

    monkeypatch.setattr(TenantProvisioner, "_connect_admin_database", counted_connect)
    monkeypatch.setattr(TenantProvisioner, "provision_s3_bucket", storage)
    task = None
    options = {"run_migrations": False, "seed_data": False, "provision_s3_bucket": True}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            readiness = await client.get(f"/api/v1/tenants/{tenant}/provisioning-status")
            assert readiness.status_code == 200 and readiness.json() == {
                "tenant": tenant,
                "database_exists": False,
                "provisioned": False,
            }
            response = await client.post(
                f"/internal/tenants/{tenant}/provision", json=options, headers={"Prefer": "respond-async"}
            )
            assert response.status_code == 202, response.text
            ticket = response.json()
            assert calls == [] and response.headers["preference-applied"] == "respond-async"
            assert (await jobs.provisioning_operation_status(TenantProvisioner(), tenant))["status"] == "queued"
            rejected = await client.post(
                f"/internal/tenants/{second}/provision", json=options, headers={"Prefer": "respond-async"}
            )
            assert rejected.status_code == 403
            assert not await provisioner.database_exists(second)
            await jobs.enqueue_provisioning(provisioner, second, {**options, "provision_s3_bucket": False})
            connections.clear()
            page = await jobs.discover_provisioning_page(provisioner, after=prefix, limit=1)
            assert connections == [provisioner.admin_database]
            assert page.pending == ((tenant, ticket["operation_id"], options),) and page.next_cursor == tenant
            connections.clear()
            next_page = await jobs.discover_provisioning_page(provisioner, after=page.next_cursor, limit=1)
            assert connections == [provisioner.admin_database] and next_page.pending[0][0] == second
            await jobs.process_provisioning_page(provisioner, after=prefix, limit=1)
            failed = await client.get(response.headers["location"])
            assert failed.json()["status"] == "failed"
            assert failed.json()["error_code"] == "provisioning_interrupted:RuntimeError"
            retry = await client.post(
                f"/internal/tenants/{tenant}/provision", json=options, headers={"Prefer": "respond-async"}
            )
            assert retry.json()["operation_id"] == ticket["operation_id"] and retry.json()["status"] == "queued"
            task = asyncio.create_task(jobs.process_provisioning_page(provisioner, after=prefix, limit=1))
            await asyncio.wait_for(entered.wait(), timeout=5)
            duplicate = await client.post(
                f"/internal/tenants/{tenant}/provision", json=options, headers={"Prefer": "respond-async"}
            )
            assert duplicate.status_code == 202 and duplicate.json()["operation_id"] == ticket["operation_id"]
            await jobs.process_provisioning_page(TenantProvisioner(), after=prefix, limit=1)
            assert len(calls) == 2
            with pytest.raises(ProvisioningBusy):
                await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            task = None
            assert (await jobs.provisioning_operation_status(TenantProvisioner(), tenant))["status"] == "queued"
            sync_waiting = asyncio.Event()
            original_status = endpoint.provisioning_operation_status

            async def observe_wait(*args):
                receipt = await original_status(*args)
                sync_waiting.set()
                return receipt

            monkeypatch.setattr(endpoint, "provisioning_operation_status", observe_wait)
            synchronous = asyncio.create_task(client.post(f"/internal/tenants/{tenant}/provision", json=options))
            await asyncio.wait_for(sync_waiting.wait(), timeout=5)
            release.set()
            await jobs.process_provisioning_page(TenantProvisioner(), after=prefix, limit=1)
            completed = await client.get(response.headers["location"])
            compatible = await asyncio.wait_for(synchronous, timeout=5)
            assert compatible.status_code == 200 and compatible.json() == completed.json()["result"]
            assert completed.json()["status"] == "completed"
            assert completed.json()["result"]["database_created"] is True and len(calls) == 3
            assert completed.json()["result"]["migrations_run"] is False
            # A stale worker snapshot must not recreate a subsequently deprovisioned database.
            await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            with pytest.raises(ProvisioningBusy):
                await provisioner.provision_tenant(tenant, **options, operation_id=ticket["operation_id"])
            assert not await provisioner.database_exists(tenant)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for target in (tenant, second):
            if await provisioner.database_exists(target):
                await provisioner.deprovision_tenant(target, force=True, deprovision_s3_bucket=False)
