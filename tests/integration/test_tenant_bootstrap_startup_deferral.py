"""Startup pre-warm of a tenant whose catalog lock is held by another converger.

The first pre-warm runs real ``bootstrap_tenant`` while another session holds
the system-KB catalog lock, so bootstrap is deferred. Once the lock is released
the next pre-warm converges the tenant: readiness turns ready, the registry no
longer carries a retry cooldown for it, and request-time initialization does
not bootstrap the tenant again.

Real Postgres; skipped without DATABASE_URL. The test owns a freshly migrated
tenant database because bootstrap writes the whole system catalog.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from agentflow_core.bootstrap import tenant_bootstrap
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.startup import Application
from agentflow_core.database.bounded_transaction import lock_wait
from agentflow_core.database.connection import get_database
from agentflow_core.knowledge import system_kbs

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
]


async def test_deferred_startup_tenant_converges_without_a_stale_cooldown(owned_tenant, monkeypatch):
    # The catalog lock wait is shortened from its production bound so a held lock is skipped quickly.
    monkeypatch.setattr(system_kbs, "lock_wait", lambda session, _seconds: lock_wait(session, 0.2))
    application = Application()
    application.registry = DatabaseBackedRegistry()
    db = await get_database()

    async with db.async_session_factory() as competing_converger:
        await competing_converger.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": system_kbs._SYSTEM_KB_CATALOG_LOCK_KEY},
        )
        await application._prewarm_tenant(owned_tenant)
        await competing_converger.rollback()

    assert application.startup_tenant_readiness()[owned_tenant] == {
        "ready": False,
        "status": "deferred",
        "reason": "tenant bootstrap deferred",
    }

    await application._prewarm_tenant(owned_tenant)

    readiness = application.startup_tenant_readiness()[owned_tenant]
    assert (readiness["ready"], readiness["status"]) == (True, "ready")
    assert owned_tenant not in application.registry._bootstrap_retry_after
    assert owned_tenant in application.registry._bootstrapped_tenants

    bootstrap_calls = 0
    real_bootstrap = tenant_bootstrap.bootstrap_tenant

    async def counting_bootstrap(target_db):
        nonlocal bootstrap_calls
        bootstrap_calls += 1
        return await real_bootstrap(target_db)

    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", counting_bootstrap)
    application.registry._name_to_id_cache.pop(owned_tenant)
    await application.registry.ensure_tenant_ready()
    assert bootstrap_calls == 0
