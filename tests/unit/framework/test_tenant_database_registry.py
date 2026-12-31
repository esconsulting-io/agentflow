from __future__ import annotations

import asyncio
import contextlib
import logging

import pytest

from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.connection import close_database, use_tenant_database_registry_for_testing
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.database.postgresql import PostgreSQLSessionPool
import agentflow_core.database.tenant_registry as tenant_registry_module
from agentflow_core.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings
from agentflow_core.utils.async_tasks import fire_and_forget
from tests.conftest import _clean_loop_environment


class _FakeDatabase:
    def __init__(self, tenant_name: str):
        self.tenant_name = tenant_name
        self.engine = None
        self.initialize_calls = 0
        self.close_calls = 0
        self.session_entries = 0
        self._factory = self._raw_session

    @property
    def async_session_factory(self):
        return self._factory

    @async_session_factory.setter
    def async_session_factory(self, factory) -> None:
        self._factory = factory

    async def initialize(self) -> None:
        self.initialize_calls += 1
        await asyncio.sleep(0)

    async def close(self) -> None:
        self.close_calls += 1

    @contextlib.asynccontextmanager
    async def _raw_session(self):
        self.session_entries += 1
        yield object()


def _settings(**overrides) -> TenantDatabaseRegistrySettings:
    values = {
        "enabled": True,
        "tenant_admission_limit": 1,
        "process_admission_limit": 2,
        "admission_timeout_seconds": 0.05,
        "retry_after_seconds": 3,
        "idle_eviction_enabled": True,
        "idle_ttl_seconds": 0.01,
        "sweep_interval_seconds": 60.0,
        "shutdown_timeout_seconds": 1.0,
    }
    values.update(overrides)
    return TenantDatabaseRegistrySettings(**values)


def _registry(*, settings: TenantDatabaseRegistrySettings | None = None, max_instances: int = 10):
    created: list[_FakeDatabase] = []

    def create_database(tenant_name: str) -> _FakeDatabase:
        database = _FakeDatabase(tenant_name)
        created.append(database)
        return database

    return (
        TenantDatabaseRegistry(
            create_database=create_database,
            max_instances=max_instances,
            settings=settings or _settings(),
        ),
        created,
    )


def test_registry_defaults_enable_admission_and_idle_eviction(monkeypatch) -> None:
    for name in (
        "DB_TENANT_REGISTRY_ENABLED",
        "DB_TENANT_IDLE_EVICTION_ENABLED",
        "DB_TENANT_ADMISSION_LIMIT",
        "DB_PROCESS_ADMISSION_LIMIT",
        "DB_POOL_SIZE",
        "DB_MAX_OVERFLOW",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = TenantDatabaseRegistrySettings.from_env()

    assert settings.enabled is True
    assert settings.idle_eviction_enabled is True
    assert settings.tenant_admission_limit == 11
    assert settings.process_admission_limit == 50


def test_registry_settings_reject_invalid_admission_limit(monkeypatch) -> None:
    monkeypatch.setenv("DB_TENANT_ADMISSION_LIMIT", "0")

    with pytest.raises(ValueError, match="DB_TENANT_ADMISSION_LIMIT"):
        TenantDatabaseRegistrySettings.from_env()


@pytest.mark.parametrize(
    "pool,overflow,process,explicit,expected",
    [(1, 10, 50, None, 11), (2, 3, 4, None, 4), (2, 0, 50, None, 2), (2, 3, 4, 1, 1)],
)
def test_implicit_admission_uses_configured_capacity_but_explicit_limit_wins(
    monkeypatch, pool, overflow, process, explicit, expected
) -> None:
    monkeypatch.setenv("DB_POOL_SIZE", str(pool))
    monkeypatch.setenv("DB_MAX_OVERFLOW", str(overflow))
    monkeypatch.setenv("DB_PROCESS_ADMISSION_LIMIT", str(process))
    if explicit is None:
        monkeypatch.delenv("DB_TENANT_ADMISSION_LIMIT", raising=False)
    else:
        monkeypatch.setenv("DB_TENANT_ADMISSION_LIMIT", str(explicit))
    settings = TenantDatabaseRegistrySettings.from_env()
    assert settings.tenant_admission_limit == expected
    _registry(settings=settings)


def test_admission_limit_above_pool_capacity_fails_the_enabled_registry(monkeypatch) -> None:
    """Admission past pool capacity queues on the pool for up to DB_POOL_TIMEOUT
    instead of failing fast — a config that reintroduces that stall must not boot
    the managed registry."""
    monkeypatch.setenv("DB_TENANT_REGISTRY_ENABLED", "true")
    monkeypatch.setenv("DB_POOL_SIZE", "5")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    monkeypatch.setenv("DB_TENANT_ADMISSION_LIMIT", "6")

    with pytest.raises(ValueError, match="exceeds pool capacity"):
        _registry(settings=TenantDatabaseRegistrySettings.from_env())


def test_stale_admission_limit_does_not_block_the_disabled_registry(monkeypatch) -> None:
    """Rollback path: with the managed registry off, a stale over-capacity limit
    must not raise. This is the exact expression the process runs at import
    (agentflow_core/database/connection.py builds the registry from from_env()), so a
    raise here is a bricked boot on the DB_TENANT_REGISTRY_ENABLED=false rollback
    — a disabled registry opens no managed lease and cannot hit the pool stall."""
    monkeypatch.setenv("DB_TENANT_REGISTRY_ENABLED", "false")
    monkeypatch.setenv("DB_POOL_SIZE", "5")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    monkeypatch.setenv("DB_TENANT_ADMISSION_LIMIT", "6")

    registry, _ = _registry(settings=TenantDatabaseRegistrySettings.from_env())

    assert registry.settings.enabled is False
    assert registry.settings.tenant_admission_limit == 6


def test_admission_limit_at_exact_pool_capacity_is_accepted(monkeypatch) -> None:
    monkeypatch.setenv("DB_TENANT_REGISTRY_ENABLED", "true")
    monkeypatch.setenv("DB_POOL_SIZE", "5")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    monkeypatch.setenv("DB_TENANT_ADMISSION_LIMIT", "5")

    registry, _ = _registry(settings=TenantDatabaseRegistrySettings.from_env())

    assert registry.settings.tenant_admission_limit == 5


@pytest.mark.asyncio
async def test_simultaneous_first_access_creates_one_database() -> None:
    registry, created = _registry()

    databases = await asyncio.gather(*(registry.get_or_create("acme") for _ in range(20)))

    assert len(created) == 1
    assert created[0].initialize_calls == 1
    assert all(database is created[0] for database in databases)
    await registry.shutdown()


@pytest.mark.asyncio
async def test_failed_initialization_keeps_one_lock_for_queued_and_new_callers() -> None:
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()
    release_second = asyncio.Event()
    created: list[_FakeDatabase] = []

    class _SequencedDatabase(_FakeDatabase):
        def __init__(self, tenant_name: str, sequence: int):
            super().__init__(tenant_name)
            self.sequence = sequence

        async def initialize(self) -> None:
            self.initialize_calls += 1
            if self.sequence == 0:
                first_started.set()
                await release_first.wait()
                raise RuntimeError("first initialization failed")
            if self.sequence == 1:
                second_started.set()
                await release_second.wait()

    def create_database(tenant_name: str) -> _FakeDatabase:
        database = _SequencedDatabase(tenant_name, len(created))
        created.append(database)
        return database

    registry = TenantDatabaseRegistry(
        create_database=create_database,
        max_instances=10,
        settings=_settings(),
    )
    first = asyncio.create_task(registry.get_or_create("acme"))
    await first_started.wait()
    queued = asyncio.create_task(registry.get_or_create("acme"))
    await asyncio.sleep(0)

    release_first.set()
    with pytest.raises(RuntimeError, match="first initialization failed"):
        await first
    await second_started.wait()
    late = asyncio.create_task(registry.get_or_create("acme"))
    await asyncio.sleep(0.01)

    assert len(created) == 2
    assert not late.done()
    release_second.set()
    queued_database, late_database = await asyncio.gather(queued, late)
    assert queued_database is created[1]
    assert late_database is created[1]
    assert created[0].close_calls == 1
    await registry.shutdown()


@pytest.mark.asyncio
async def test_failure_after_publication_removes_and_closes_tenant_database(monkeypatch) -> None:
    registry, created = _registry()

    def fail_after_publication(*_args, **_kwargs) -> None:
        raise RuntimeError("logging failed")

    # Database fixture teardown shares this logger and must run after fault injection ends.
    with monkeypatch.context() as logging_failure:
        logging_failure.setattr(tenant_registry_module.logger, "debug", fail_after_publication)
        with pytest.raises(RuntimeError, match="logging failed"):
            await registry.get_or_create("acme")

    assert registry.instances == {}
    assert registry._entries == {}
    assert registry._creating == set()
    assert created[0].close_calls == 1
    await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting_scope", ["tenant", "process"])
@pytest.mark.parametrize("grant_at_cancel", [False, True])
async def test_cancelled_waiter_releases_process_and_tenant_admission(waiting_scope, grant_at_cancel) -> None:
    registry, _ = _registry(
        settings=_settings(
            admission_timeout_seconds=1.0,
            tenant_admission_limit=1 if waiting_scope == "tenant" else 2,
            process_admission_limit=2 if waiting_scope == "tenant" else 1,
        )
    )
    database = await registry.get_or_create("acme")
    release = asyncio.Event()
    entered = asyncio.Event()

    async def hold_slot() -> None:
        async with database.async_session_factory():
            entered.set()
            await release.wait()

    holder = asyncio.create_task(hold_slot())
    await entered.wait()
    waiter = asyncio.create_task(database.async_session_factory().__aenter__())
    gate = registry._entries["acme"].tenant_gate if waiting_scope == "tenant" else registry._process_gate
    while gate.waiting == 0:
        await asyncio.sleep(0)
    if grant_at_cancel:
        # Grant admission and cancel in the same event-loop turn. Cancellation
        # must still reach the caller when the semaphore becomes available.
        release.set()
        asyncio.get_running_loop().call_soon(waiter.cancel)
    else:
        waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    await holder

    async with database.async_session_factory():
        pass
    assert registry._process_gate.active == 0
    assert registry._entries["acme"].pending_leases == 0
    assert registry._entries["acme"].tenant_gate.active == 0
    await registry.shutdown()


@pytest.mark.asyncio
async def test_session_error_releases_admission_permits() -> None:
    registry, _ = _registry()
    database = await registry.get_or_create("acme")

    with pytest.raises(RuntimeError, match="boom"):
        async with database.async_session_factory():
            raise RuntimeError("boom")

    async with database.async_session_factory():
        pass
    assert registry._process_gate.active == 0
    assert registry._entries["acme"].tenant_gate.active == 0
    await registry.shutdown()


@pytest.mark.asyncio
async def test_saturation_fails_within_configured_timeout() -> None:
    registry, _ = _registry(settings=_settings(admission_timeout_seconds=0.02))
    database = await registry.get_or_create("acme")
    release = asyncio.Event()

    async def hold_slot() -> None:
        async with database.async_session_factory():
            await release.wait()

    holder = asyncio.create_task(hold_slot())
    await asyncio.sleep(0)
    # The slot is still held, so raising here proves admission gave up instead of waiting for release.
    with pytest.raises(DatabaseBusyError) as caught:
        async with database.async_session_factory():
            pass

    assert caught.value.scope == "tenant"
    assert caught.value.retry_after_seconds == 3
    release.set()
    await holder
    await registry.shutdown()


@pytest.mark.asyncio
async def test_idle_eviction_waits_for_active_lease_then_disposes_once_and_recreates() -> None:
    registry, created = _registry()
    database = await registry.get_or_create("acme")
    entry = registry._entries["acme"]

    async with database.async_session_factory():
        entry.last_used_at = 0
        assert await registry.evict_idle() == 0
        assert database.close_calls == 0

    entry.last_used_at = 0
    assert await registry.evict_idle() == 1
    assert database.close_calls == 1
    assert await registry.evict_idle() == 0

    replacement = await registry.get_or_create("acme")
    assert replacement is not database
    assert len(created) == 2
    await registry.shutdown()
    assert database.close_calls == 1
    assert replacement.close_calls == 1


@pytest.mark.asyncio
async def test_stale_session_factory_retries_when_replacement_is_evicted(monkeypatch) -> None:
    registry, created = _registry()
    stale_database = await registry.get_or_create("acme")
    registry._entries["acme"].last_used_at = 0
    assert await registry.evict_idle() == 1
    original_get_or_create = registry.get_or_create
    replacement_evicted = False

    async def create_with_interleaved_eviction(tenant_name: str):
        nonlocal replacement_evicted
        database = await original_get_or_create(tenant_name)
        if not replacement_evicted:
            registry._entries[tenant_name].last_used_at = 0
            assert await registry.evict_idle() == 1
            replacement_evicted = True
        return database

    monkeypatch.setattr(registry, "get_or_create", create_with_interleaved_eviction)

    async with stale_database.async_session_factory():
        pass

    assert replacement_evicted is True
    assert len(created) == 3
    assert registry.instances["acme"] is created[2]
    await registry.shutdown()


@pytest.mark.asyncio
async def test_pool_replacement_is_debug_only_but_shutdown_is_visible(caplog, monkeypatch) -> None:
    # Exercise the real lazy engines without a fleet schema probe or a network connection.
    monkeypatch.setenv("TENANT", "acme")
    config = DatabaseConfig(database_type="postgresql", connection_string="postgresql+asyncpg://localhost/test")
    registry = TenantDatabaseRegistry(
        create_database=lambda _: PostgreSQLSessionPool(config), max_instances=1, settings=_settings()
    )
    logger = tenant_registry_module.logger.logger
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        try:
            first = await registry.get_or_create("acme")
            async with first.async_session_factory():
                pass
            await registry.get_or_create("globex")
        finally:
            await registry.shutdown()

    levels = {
        (getattr(record, "event", None), getattr(record, "data", {}).get("reason"), record.levelno)
        for record in caplog.records
        if record.module in {"postgresql", "tenant_registry"}
    }
    assert levels == {
        ("database.pool.initialized", None, logging.DEBUG),
        ("database.pool.closed", None, logging.DEBUG),
        ("database.registry.tenant_initialized", None, logging.DEBUG),
        ("database.registry.tenant_disposed", "capacity", logging.DEBUG),
        ("database.registry.tenant_disposed", "shutdown", logging.INFO),
    }


@pytest.mark.asyncio
async def test_capacity_uses_lru_idle_entry_without_waiting_for_ttl() -> None:
    registry, created = _registry(max_instances=1)
    first = await registry.get_or_create("acme")
    async with first.async_session_factory():
        pass

    second = await registry.get_or_create("globex")

    assert first.close_calls == 1
    assert second is created[1]
    assert list(registry.instances) == ["globex"]
    await registry.shutdown()


@pytest.mark.asyncio
async def test_capacity_waits_for_pinned_entries_then_evicts_one() -> None:
    registry, created = _registry(
        settings=_settings(process_admission_limit=1, admission_timeout_seconds=5.0),
        max_instances=2,
    )
    first = await registry.get_or_create("acme")
    waiting = await registry.get_or_create("globex")
    release = asyncio.Event()
    holder_entered = asyncio.Event()

    async def hold_process_slot() -> None:
        async with first.async_session_factory():
            holder_entered.set()
            await release.wait()

    async def wait_for_process_slot() -> None:
        async with waiting.async_session_factory():
            pass

    holder = asyncio.create_task(hold_process_slot())
    await holder_entered.wait()
    waiter = asyncio.create_task(wait_for_process_slot())
    while registry._entries["globex"].pending_leases == 0:
        await asyncio.sleep(0)

    creator = asyncio.create_task(registry.get_or_create("initech"))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not creator.done()
    assert first.close_calls == 0
    assert waiting.close_calls == 0

    release.set()
    await holder
    await waiter
    third = await creator

    assert third is created[2]
    assert first.close_calls + waiting.close_calls == 1
    assert set(registry.instances) in ({"acme", "initech"}, {"globex", "initech"})
    await registry.shutdown()


@pytest.mark.asyncio
async def test_waiter_reuses_an_idle_pool_when_its_first_lease_reservation_expires() -> None:
    registry, _ = _registry(settings=_settings(admission_timeout_seconds=0.1), max_instances=1)
    try:
        unused = await registry.get_or_create("acme")
        # No lease is ever acquired or released to signal the waiting tenant.
        await asyncio.sleep(0.04)
        other = await registry.get_or_create("globex")
        assert unused.close_calls == 1
        async with other.async_session_factory():
            assert other.session_entries == 1
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_capacity_saturation_fails_with_retryable_instance_busy_within_timeout() -> None:
    registry, _ = _registry(settings=_settings(admission_timeout_seconds=0.02), max_instances=1)
    database = await registry.get_or_create("acme")
    release = asyncio.Event()
    holder_entered = asyncio.Event()

    async def hold_lease() -> None:
        async with database.async_session_factory():
            holder_entered.set()
            await release.wait()

    holder = asyncio.create_task(hold_lease())
    await holder_entered.wait()
    # The only lease is still held, so raising here proves capacity admission gave up instead of waiting.
    with pytest.raises(DatabaseBusyError) as caught:
        await registry.get_or_create("globex")

    assert caught.value.scope == "instance"
    assert caught.value.retry_after_seconds == 3
    assert database.close_calls == 0
    assert list(registry.instances) == ["acme"]
    release.set()
    await holder
    await registry.shutdown()


@pytest.mark.asyncio
async def test_reaper_continues_after_transient_sweep_error(monkeypatch) -> None:
    registry, _ = _registry(settings=_settings(sweep_interval_seconds=0.001))
    recovered = asyncio.Event()
    sweep_calls = 0

    async def flaky_sweep() -> int:
        nonlocal sweep_calls
        sweep_calls += 1
        if sweep_calls == 1:
            raise RuntimeError("transient sweep failure")
        recovered.set()
        return 0

    monkeypatch.setattr(registry, "evict_idle", flaky_sweep)
    await registry.get_or_create("acme")

    await asyncio.wait_for(recovered.wait(), timeout=0.5)
    assert sweep_calls >= 2
    await registry.shutdown()


@pytest.mark.asyncio
async def test_shutdown_drains_active_session_before_dispose() -> None:
    registry, _ = _registry()
    database = await registry.get_or_create("acme")
    release = asyncio.Event()
    entered = asyncio.Event()

    async def hold_session() -> None:
        async with database.async_session_factory():
            entered.set()
            await release.wait()

    holder = asyncio.create_task(hold_session())
    await entered.wait()
    shutdown = asyncio.create_task(registry.shutdown())
    await asyncio.sleep(0.02)
    assert not shutdown.done()
    assert database.close_calls == 0

    release.set()
    await holder
    await shutdown
    assert database.close_calls == 1


@pytest.mark.asyncio
async def test_shutdown_cancels_tenant_initialization_after_drain_timeout() -> None:
    initialize_started = asyncio.Event()
    initialize_blocked = asyncio.Event()
    created: list[_FakeDatabase] = []

    class _BlockedInitializeDatabase(_FakeDatabase):
        async def initialize(self) -> None:
            self.initialize_calls += 1
            initialize_started.set()
            await initialize_blocked.wait()

    def create_database(tenant_name: str) -> _FakeDatabase:
        database = _BlockedInitializeDatabase(tenant_name)
        created.append(database)
        return database

    registry = TenantDatabaseRegistry(
        create_database=create_database,
        max_instances=10,
        settings=_settings(shutdown_timeout_seconds=0.01),
    )
    initializing = asyncio.create_task(registry.get_or_create("acme"))
    await initialize_started.wait()

    await registry.shutdown()
    with pytest.raises(asyncio.CancelledError):
        await initializing

    assert registry._creating == set()
    assert registry._creation_tasks == set()
    assert created[0].close_calls == 1
    assert await registry.reset_after_shutdown() is True
    assert registry._draining is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "expected"), [(True, [1, 2, 1, 0]), (False, [])])
async def test_managed_registry_keeps_reporting_the_checked_out_gauge(enabled, expected, monkeypatch) -> None:
    from types import SimpleNamespace

    from sqlalchemy import create_engine
    from sqlalchemy.pool import QueuePool

    reported: list[int] = []

    def gauge(name, value, **kwargs):
        if name == "database.pool.checked_out":
            assert kwargs == {"include_tenant": False}
            reported.append(value)

    monkeypatch.setattr(tenant_registry_module, "safe_gauge", gauge)
    sync_engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=2, max_overflow=0)

    def create_database(tenant_name: str) -> _FakeDatabase:
        database = _FakeDatabase(tenant_name)
        database.engine = SimpleNamespace(sync_engine=sync_engine)
        return database

    registry = TenantDatabaseRegistry(
        create_database=create_database, max_instances=10, settings=_settings(enabled=enabled)
    )
    try:
        await registry.get_or_create("gauge-tenant")
        with sync_engine.connect(), sync_engine.connect():
            assert registry._entries["gauge-tenant"].checked_out == 2
        assert reported == expected
    finally:
        await registry.shutdown()
        sync_engine.dispose()


@pytest.mark.asyncio
async def test_hot_tenant_waiters_leave_process_capacity_for_another_tenant() -> None:
    registry, _ = _registry(settings=_settings(admission_timeout_seconds=1.0))
    hot = await registry.get_or_create("hot")
    other = await registry.get_or_create("other")
    async with hot.async_session_factory():
        waiter = asyncio.create_task(hot.async_session_factory().__aenter__())
        try:
            while registry._entries["hot"].tenant_gate.waiting == 0:
                await asyncio.sleep(0)
            async with other.async_session_factory():
                assert other.session_entries == 1
        finally:
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
    async with hot.async_session_factory():
        pass
    assert registry._process_gate.active == 0
    assert registry._entries["hot"].tenant_gate.active == 0
    await registry.shutdown()


async def _reopen_registry_when_cancelled(registry: TenantDatabaseRegistry) -> None:
    """Settle in the database on cancellation, as a follow-up run does. At loop close that starts a reaper too late
    for asyncio to cancel it."""
    try:
        await asyncio.Event().wait()
    finally:
        await asyncio.create_task(registry.get_or_create("acme"))


def test_a_reaper_left_on_a_closed_loop_fails_one_shutdown_and_leaves_the_registry_usable() -> None:
    """Fails if a shutdown that cannot stop its reaper hides the error, skips disposal, or blocks later use."""
    registry, created = _registry()

    async def leave_work_running() -> None:
        fire_and_forget(_reopen_registry_when_cancelled(registry), description="leftover")
        await asyncio.sleep(0)

    async def close() -> None:
        with use_tenant_database_registry_for_testing(registry):
            await close_database()

    async def use_again() -> None:
        await registry.get_or_create("acme")
        await close()

    asyncio.run(leave_work_running())
    with pytest.raises(RuntimeError, match="Event loop is closed"):
        asyncio.run(close())
    assert [database.close_calls for database in created] == [1]
    asyncio.run(use_again())
    assert [database.close_calls for database in created] == [1, 1]


def test_the_test_environment_ends_leftover_work_before_it_closes_the_database(monkeypatch) -> None:
    """Fails if work a test leaves running can reopen the registry after its teardown and break the next test."""
    registry, created = _registry()

    async def test_that_leaves_work_running() -> None:
        async with _clean_loop_environment(monkeypatch):
            fire_and_forget(_reopen_registry_when_cancelled(registry), description="leftover")
            await asyncio.sleep(0)

    with use_tenant_database_registry_for_testing(registry):
        asyncio.run(test_that_leaves_work_running())
    assert [database.close_calls for database in created] == [1]
    assert registry.instances == {}
