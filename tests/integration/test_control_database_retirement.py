"""Optional deployment evidence preserves populated accounting across rollback."""

from contextlib import asynccontextmanager
from typing import AsyncIterator
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.tenant_scope import CURRENT_TENANT
from tests.fixtures.session_database import clone_migrated_tenant
from tests.integration.test_execution_charge_persistence_postgres import _sync_root_url

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@asynccontextmanager
async def _migrated_database() -> AsyncIterator[str]:
    name = f"control-retirement-{uuid4().hex[:10]}"
    await clone_migrated_tenant(name)
    try:
        yield sa.engine.make_url(_sync_root_url()).set(database=name).render_as_string(hide_password=False)
    finally:
        await TenantProvisioner().deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


async def test_tenant_routing_and_background_usage_stay_in_the_selected_database(monkeypatch):
    from dataclasses import replace
    from decimal import Decimal
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from agentflow_core import outbox_service
    from agentflow_core.config.settings import settings
    from agentflow_core.database import connection
    from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService
    from agentflow_core.workers import outbox_handlers
    from tests.integration.test_execution_charge_persistence_postgres import _usage_event

    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "context")
    monkeypatch.setenv("TENANT", "tenant-a")
    async with _migrated_database() as url_a, _migrated_database() as url_b:
        databases = {}
        engines = []
        for tenant, url in (("tenant-a", url_a), ("tenant-b", url_b)):
            engine = create_async_engine(url.replace("+psycopg", "+asyncpg"))
            engines.append(engine)
            databases[tenant] = SimpleNamespace(async_session_factory=async_sessionmaker(engine))

        async def lookup(tenant):
            return databases[tenant]

        monkeypatch.setattr(connection._tenant_database_registry, "get_or_create", lookup)
        try:
            # Ambient standalone configuration must never admit an unbound multi-tenant task.
            token = connection.set_current_tenant(None)
            try:
                with pytest.raises(RuntimeError, match="Tenant is required"):
                    await connection.get_database()
            finally:
                CURRENT_TENANT.reset(token)
            for tenant in databases:
                async with connection.tenant_context(tenant):
                    db = await connection.get_database()
                    assert db is databases[tenant]
                    # A provider rejection supplies a valid zero-cost event for the routing flow.
                    event = replace(
                        _usage_event(),
                        tenant_name=tenant,
                        installation_id=None,
                        success=False,
                        error_type="ProviderRejected",
                        input_tokens=0,
                        output_tokens=0,
                        total_cost_usd=Decimal("0"),
                        execution_charge=None,
                        billing_scope_id=None,
                        credential_version_id=None,
                    )
                    async with db.async_session_factory() as session:
                        await outbox_service.enqueue_outbox_in_session(session, "record_llm_usage", event.to_payload())
                        await session.commit()
                    assert await outbox_service.drain_outbox(limit=1) == 1
                    async with db.async_session_factory() as session:
                        assert (
                            await session.execute(sa.text("SELECT tenant_name, installation_id FROM llm_usage_events"))
                        ).all() == [(tenant, None)]
                        assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0

            async with connection.tenant_context("tenant-a"):
                with pytest.raises(ValueError, match="Provider configuration tenant differs"):
                    async with TenantLLMService()._database_for_tenant("tenant-b"):
                        pytest.fail("Conflicting provider configuration must not access the other database")

            # An explicit payload cannot redirect a worker already scoped to B.
            # A missing worker scope must not use the process's default tenant.
            for context in ("tenant-b", None):
                previous = connection.get_current_tenant()
                connection.set_current_tenant(context)
                try:
                    with pytest.raises(ValueError, match="must match the active worker tenant"):
                        await outbox_handlers._record_llm_usage(_usage_event().to_payload())
                finally:
                    connection.set_current_tenant(previous)
            for db in databases.values():
                async with db.async_session_factory() as session:
                    assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 1
        finally:
            for engine in engines:
                await engine.dispose()
