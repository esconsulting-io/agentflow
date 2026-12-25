from __future__ import annotations

import asyncio
from datetime import timedelta
import os
import time

import pytest
from sqlalchemy import text
from sqlalchemy.engine.url import make_url

from agentflow_core.database.admission_retry import interactive_admission_retry
from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings

pytestmark = [
    pytest.mark.integration,
]


def _postgres_registry(
    *, managed: bool = True, max_instances: int = 2
) -> tuple[TenantDatabaseRegistry, list[PostgreSQLSessionPool]]:
    databases: list[PostgreSQLSessionPool] = []
    database_url = make_url(os.environ["DATABASE_URL"])
    if database_url.drivername in {"postgres", "postgresql"}:
        database_url = database_url.set(drivername="postgresql+asyncpg")

    def create_database(tenant_name: str) -> PostgreSQLSessionPool:  # noqa: ARG001
        database = PostgreSQLSessionPool(
            DatabaseConfig(
                database_type="postgresql",
                connection_string=database_url.render_as_string(hide_password=False),
                pool_size=1,
                max_overflow=0,
                pool_timeout=30,
            )
        )
        databases.append(database)
        return database

    settings = TenantDatabaseRegistrySettings(
        enabled=managed,
        tenant_admission_limit=1,
        process_admission_limit=1,
        admission_timeout_seconds=0.05,
        retry_after_seconds=1,
        idle_eviction_enabled=True,
        idle_ttl_seconds=0.01,
        sweep_interval_seconds=60,
        shutdown_timeout_seconds=1,
    )
    return TenantDatabaseRegistry(
        create_database=create_database, max_instances=max_instances, settings=settings
    ), databases


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_cancel", [False, True])
async def test_cancellation_during_capacity_eviction_does_not_strand_the_creation_slot(monkeypatch, repeat_cancel):
    registry, databases = _postgres_registry(max_instances=1)
    original = await registry.get_or_create("original")
    async with original.async_session_factory() as session:
        original_pid = await session.scalar(text("SELECT pg_backend_pid()"))
    disposing = asyncio.Event()
    release = asyncio.Event()
    close = original.close

    async def pause_disposal():
        disposing.set()
        await release.wait()
        await close()

    monkeypatch.setattr(original, "close", pause_disposal)
    creation = asyncio.create_task(registry.get_or_create("cancelled"))
    try:
        await asyncio.wait_for(disposing.wait(), timeout=5)
        creation.cancel()
        await asyncio.sleep(0)
        if repeat_cancel:
            creation.cancel()
            await asyncio.sleep(0)
        assert not creation.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await creation
        replacement = await registry.get_or_create("replacement")
        async with replacement.async_session_factory() as session:
            assert await session.scalar(text("SELECT 42")) == 42
            assert not await session.scalar(
                text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = :pid)"), {"pid": original_pid}
            )
    finally:
        release.set()
        creation.cancel()
        await asyncio.gather(creation, return_exceptions=True)
        await registry.shutdown()
        for database in databases:
            await database.close()


@pytest.mark.asyncio
async def test_chat_recovers_one_refused_checkout_without_replaying_the_transaction(monkeypatch):
    registry, _ = _postgres_registry()
    database = await registry.get_or_create("postgres-test")
    refused = asyncio.Event()
    writes = []

    def observe(metric, **kwargs):
        if metric == "database.admission.saturated":
            refused.set()

    monkeypatch.setattr("agentflow_core.database.tenant_registry.safe_increment", observe)

    async def chat():
        async with interactive_admission_retry("chat"), database.async_session_factory() as session:
            writes.append(await session.scalar(text("SELECT 42")))

    try:
        async with database.async_session_factory() as holder:
            await holder.execute(text("SELECT 1"))
            task = asyncio.create_task(chat())
            await asyncio.wait_for(refused.wait(), timeout=2)
        await task
        assert writes == [42]
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_postgres_checkout_blocks_eviction_saturates_quickly_and_recreates() -> None:
    registry, databases = _postgres_registry()
    database = await registry.get_or_create("postgres-test")
    entry = registry._entries["postgres-test"]
    release = asyncio.Event()
    checked_out = asyncio.Event()

    async def hold_connection() -> None:
        async with database.async_session_factory() as session:
            await session.execute(text("SELECT 1"))
            checked_out.set()
            await release.wait()

    holder = asyncio.create_task(hold_connection())
    await checked_out.wait()
    entry.last_used_at = 0
    assert entry.checked_out == 1
    assert await registry.evict_idle() == 0

    started = time.monotonic()
    with pytest.raises(DatabaseBusyError):
        async with database.async_session_factory():
            pass
    assert time.monotonic() - started < 0.2

    release.set()
    await holder
    entry.last_used_at = 0
    assert await registry.evict_idle() == 1
    replacement = await registry.get_or_create("postgres-test")
    assert replacement is not database
    assert len(databases) == 2
    await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_postgres_failure_cancellation_and_shutdown_return_borrowers(managed) -> None:
    registry, _databases = _postgres_registry(managed=managed)
    database = await registry.get_or_create("lifecycle-test")
    factory = database.async_session_factory
    entry = registry._entries["lifecycle-test"]
    try:
        from sqlalchemy.exc import DBAPIError

        with pytest.raises(DBAPIError):
            async with database.async_session_factory() as session:
                await session.execute(text("SELECT 1 / 0"))
        assert entry.checked_out == entry.active_leases == entry.pending_leases == 0

        query_started = asyncio.Event()
        from sqlalchemy import event

        def before_query(_conn, _cursor, statement, _params, _context, _many):
            if "pg_sleep" in statement:
                query_started.set()

        event.listen(database.engine.sync_engine, "before_cursor_execute", before_query)

        async def slow_query():
            async with database.async_session_factory() as session:
                await session.execute(text("SELECT pg_sleep(30)"))

        task = asyncio.create_task(slow_query())
        try:
            await query_started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", before_query)
        assert entry.checked_out == entry.active_leases == entry.pending_leases == 0
        async with database.async_session_factory() as session:
            assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
            shutdown = asyncio.create_task(registry.shutdown())
            await asyncio.sleep(0)
            assert not shutdown.done(), "Shutdown disposed a pool with an active borrower"
        await shutdown
        assert entry.checked_out == 0
        assert await registry.reset_after_shutdown()
        with pytest.raises(RuntimeError, match="shutting down"):
            async with factory():
                pass
        replacement = await registry.get_or_create("lifecycle-test")
        assert replacement is not database
        async with replacement.async_session_factory() as session:
            assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_real_pool_reports_checkout_and_hold_once_in_both_registry_modes(enabled, monkeypatch):
    from collections import Counter

    import agentflow_core.database.connection_metrics as connection_metrics
    import agentflow_core.database.tenant_registry as registry_module

    counts = Counter()
    timings = Counter()

    def increment(name, **_kwargs):
        counts[name] += 1

    def histogram(name, _value, **_kwargs):
        timings[name] += 1

    # Observe both owners: retaining the old registry emission would double
    # the managed-mode counts and corrupt the reuse/open ratio.
    for module in [connection_metrics, registry_module]:
        monkeypatch.setattr(module, "safe_increment", increment)
        monkeypatch.setattr(module, "safe_histogram", histogram)
    registry, _ = _postgres_registry(managed=enabled)
    try:
        db = await registry.get_or_create("pool-metrics-owned")
        async with db.async_session_factory() as session:
            assert (await session.execute(text("SELECT 42"))).scalar_one() == 42
        assert counts["database.connection.opened"] == 1
        counts.clear()
        timings.clear()
        for _ in range(3):
            async with db.async_session_factory() as session:
                assert (await session.execute(text("SELECT 42"))).scalar_one() == 42
        assert counts["database.pool.checkout"] == counts["database.pool.checkin"] == 3
        assert timings["database.pool.connection_hold_seconds"] == 3
        assert counts["database.connection.opened"] == 0
        assert db.engine is not None and db.engine.pool.checkedout() == 0
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_pool_diagnostic_rejects_budget_that_has_no_room_for_readiness():
    from argparse import Namespace

    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from scripts.benchmark_connection_pool import _run

    url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+asyncpg")
    probe = create_async_engine(url, poolclass=NullPool)
    try:
        async with probe.connect() as connection:
            maximum = int(await connection.scalar(text("SHOW max_connections")))
    finally:
        await probe.dispose()
    result = await _run(
        Namespace(
            database_url_env="DATABASE_URL",
            allow_remote=False,
            baseline=1,
            candidate=1,
            capacity=1,
            concurrency=1,
            waves=2,
            replicas=1,
            workers=1,
            tenant_pools=1,
            reserved=0,
            other_connections=maximum - 1,
        )
    )
    assert result["fleet_budget"] == {
        "peak_application_connections": 2,
        "readiness_connections": 1,
        "available_after_reserved_and_other_clients": 1,
        "headroom": -1,
        "status": "exceeds declared budget",
    }
    for profile in ("baseline", "candidate"):
        counts = result[profile]["totals_after_dispose"]
        assert counts["checkouts"] == counts["checkins"] == 2
        assert counts["opens"] == counts["closes"] == 1


@pytest.mark.asyncio
async def test_effective_defaults_bound_managed_burst_and_retain_one_idle_connection(monkeypatch):
    """The production defaults admit eleven leases over a one-idle-slot, eleven-physical-slot pool."""
    from contextlib import AsyncExitStack

    from agentflow_core.database.connection import parse_database_url

    for name in (
        "DB_POOL_SIZE",
        "DB_MAX_OVERFLOW",
        "DB_TENANT_REGISTRY_ENABLED",
        "DB_TENANT_IDLE_EVICTION_ENABLED",
        "DB_TENANT_ADMISSION_LIMIT",
        "DB_PROCESS_ADMISSION_LIMIT",
    ):
        monkeypatch.delenv(name, raising=False)
    config = parse_database_url(os.environ["DATABASE_URL"])
    settings = TenantDatabaseRegistrySettings.from_env()
    assert (config.pool_size, config.max_overflow, settings.tenant_admission_limit) == (1, 10, 11)
    assert settings.enabled is True
    assert settings.idle_eviction_enabled is True
    registry = TenantDatabaseRegistry(
        create_database=lambda _tenant: PostgreSQLSessionPool(config), max_instances=2, settings=settings
    )
    try:
        database = await registry.get_or_create("bounded-defaults")
        async with AsyncExitStack() as stack:
            backends = set()
            for _ in range(11):
                session = await stack.enter_async_context(database.async_session_factory())
                backends.add(await session.scalar(text("SELECT pg_backend_pid()")))
            assert len(backends) == 11
            with pytest.raises(DatabaseBusyError) as rejected:
                async with database.async_session_factory():
                    raise AssertionError("A twelfth lease exceeded physical-capacity admission")
            assert rejected.value.scope == "tenant"
        assert database.engine.pool.checkedout() == 0
        assert database.engine.pool.size() == 1
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_database_timezone_cannot_shift_utc_naive_orm_defaults(processing_tenant):
    """ORM timestamp defaults must store the true UTC instant, whatever the operator's database-local time zone."""
    from uuid import uuid4

    from sqlalchemy import func, select

    from agentflow_core.database.connection import get_database
    from agentflow_core.database.migration_models import Agent

    assert processing_tenant.startswith("owned-test-")
    current = await get_database()
    assert make_url(current.config.connection_string).database == processing_tenant
    assert current.engine is not None
    quoted = current.engine.dialect.identifier_preparer.quote(processing_tenant)
    async with current.async_session_factory() as session, session.begin():
        await session.execute(text(f"ALTER DATABASE {quoted} SET timezone TO 'America/New_York'"))

    # Fresh physical connections must preserve the same UTC storage contract
    # with either supported prepared-statement mode. This is a direct PG test,
    # not a claim that a proxy was deployed for this fixture.
    for pgbouncer_mode in (False, True):
        database = PostgreSQLSessionPool(current.config.model_copy(update={"pgbouncer_mode": pgbouncer_mode}))
        try:
            await database.initialize()
            async with database.async_session_factory() as session, session.begin():
                zone = await session.scalar(text("SHOW TimeZone"))
                agent = Agent(id=uuid4().hex, name=f"TimezoneFixture-{uuid4().hex}", is_system_agent=False)
                session.add(agent)
                await session.flush()
                utc = await session.scalar(select(func.now()))
                assert agent.created_at == utc, (zone, agent.created_at, utc, pgbouncer_mode)
                assert agent.created_at.utcoffset() == timedelta(0)
                assert agent.updated_at == utc
                assert zone == "UTC"
        finally:
            await database.close()
