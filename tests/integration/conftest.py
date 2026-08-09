"""Isolated PostgreSQL fixtures for ownership integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa

from framework.database.connection import _tenant_database_registry, get_database, tenant_context
from framework.database.tenant_provisioning import TenantProvisioner

_PROCESSING_TENANT_PREFIX = "processing-test-"


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def disposable_processing_tenant() -> AsyncIterator[str]:
    """Create a migrated database that cannot alias a configured tenant."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("Ownership integration tests require DATABASE_URL")

    tenant = f"{_PROCESSING_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    created = False
    try:
        created = await provisioner.create_database(tenant)
        if not created:
            raise RuntimeError(f"Disposable processing database already exists: {tenant}")
        await provisioner.run_migrations(tenant)
        yield tenant
    finally:
        if created:
            entry = _tenant_database_registry.detach_for_testing(tenant)
            if entry is not None:
                await entry.close()
            result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            if not result.database_dropped:
                raise RuntimeError(f"Disposable processing database was not dropped: {tenant}")


@pytest_asyncio.fixture
async def processing_tenant(
    disposable_processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[str]:
    """Bind a test to the generated database and verify the live connection."""
    monkeypatch.setenv("TENANT", disposable_processing_tenant)
    async with tenant_context(disposable_processing_tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            current_database = await session.scalar(sa.text("SELECT current_database()"))
        if current_database != disposable_processing_tenant:
            raise RuntimeError(
                f"Refusing ownership test write: expected {disposable_processing_tenant!r}, "
                f"connected to {current_database!r}"
            )
        yield disposable_processing_tenant
