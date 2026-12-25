"""Trusted extension sessions must honour the request tenant even in standalone deployments."""

import pytest
from sqlalchemy import text

from agentflow_core.database.connection import CURRENT_TENANT, set_current_tenant
from agentflow_core.extensions.api.persistence import bound_tenant_session, get_async_session, tenant_context

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_bound_session_isolates_rows(disposable_processing_tenant, disposable_bootstrapped_tenant, monkeypatch):
    tenants = (disposable_processing_tenant, disposable_bootstrapped_tenant)
    monkeypatch.setenv("TENANT", tenants[0])
    token = set_current_tenant(None)
    created = []
    try:
        with pytest.raises(RuntimeError, match="An explicit tenant binding is required"):
            async with bound_tenant_session():
                pytest.fail("Used standalone configuration without a bound tenant")
        for tenant in tenants:
            async with tenant_context(tenant), get_async_session() as session, session.begin():
                assert await session.scalar(text("SELECT current_database()")) == tenant
                await session.execute(text("CREATE TABLE extension_session_probe (owner text)"))
                await session.execute(text("INSERT INTO extension_session_probe VALUES (:owner)"), {"owner": tenant})
            created.append(tenant)
        for tenant in tenants:
            async with tenant_context(tenant), bound_tenant_session() as session:
                assert (await session.scalars(text("SELECT owner FROM extension_session_probe"))).all() == [tenant]
    finally:
        CURRENT_TENANT.reset(token)
        for tenant in created:
            async with tenant_context(tenant), get_async_session() as session, session.begin():
                await session.execute(text("DROP TABLE IF EXISTS extension_session_probe"))
