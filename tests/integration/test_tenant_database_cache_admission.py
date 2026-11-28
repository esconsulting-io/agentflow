"""Tenant database cache admission when worker fan-out touches more tenants than the cache holds."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import uuid

import pytest
import pytest_asyncio

from framework.database import connection
from framework.database.tenant_provisioning import TenantProvisioner
from framework.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings
from framework.workers.outbox_worker import poll_tenant
from tests.fixtures.session_database import clone_migrated_tenant

_TENANT_PREFIX = "cache-admission-"
_CACHE_SLOTS = 2


@pytest_asyncio.fixture
async def worker_tenants(requires_database) -> AsyncIterator[list[str]]:  # noqa: ARG001
    tenants = [f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}" for _ in range(_CACHE_SLOTS + 1)]
    for tenant in tenants:
        await clone_migrated_tenant(tenant)
    try:
        yield tenants
    finally:
        provisioner = TenantProvisioner()
        for tenant in tenants:
            result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            if not result.database_dropped:
                raise RuntimeError(f"Disposable tenant database was not dropped: {tenant}")


@pytest_asyncio.fixture
async def bounded_registry(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[TenantDatabaseRegistry]:
    registry = TenantDatabaseRegistry(
        create_database=connection._create_tenant_database,
        max_instances=_CACHE_SLOTS,
        settings=TenantDatabaseRegistrySettings(
            enabled=True,
            tenant_admission_limit=1,
            process_admission_limit=1,
            admission_timeout_seconds=30.0,
            idle_eviction_enabled=True,
        ),
    )
    monkeypatch.setattr(connection, "_tenant_database_registry", registry)
    try:
        yield registry
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_outbox_poll_fan_out_wider_than_the_cache_completes_for_every_tenant(
    worker_tenants: list[str],
    bounded_registry: TenantDatabaseRegistry,
) -> None:
    """Concurrent first polls of more tenants than cache slots all drain instead of failing at capacity."""
    results = await asyncio.gather(*(poll_tenant(tenant) for tenant in worker_tenants), return_exceptions=True)

    assert results == [0] * len(worker_tenants)
    assert len(bounded_registry.instances) == _CACHE_SLOTS
    assert set(bounded_registry.instances) < set(worker_tenants)
