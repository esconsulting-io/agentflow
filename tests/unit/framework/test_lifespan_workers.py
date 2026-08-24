"""Unit tests for lifespan background worker loops."""

import asyncio
from contextvars import Token
from unittest.mock import AsyncMock, Mock

import pytest

from app import lifespan as lifespan_module
from framework.database.connection import set_current_tenant as real_set_current_tenant
from framework.slack import http_dispatcher

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
async def test_model_catalog_replica_sync_retries_and_converges(monkeypatch):
    from framework.llm import model_catalog

    service = Mock()
    service.load_persisted_snapshot_from_database = AsyncMock(
        side_effect=[RuntimeError("temporary database failure"), True]
    )
    sleep_calls = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(model_catalog, "get_model_catalog_service", lambda: service)
    warning = Mock()
    monkeypatch.setattr(lifespan_module.logger, "warning", warning)

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_model_catalog_replica_sync()

    assert service.load_persisted_snapshot_from_database.await_count == 2
    warning.assert_called_once()
    assert warning.call_args.kwargs["event"] == "model_catalog.replica_sync_failed"


@pytest.mark.asyncio
async def test_expired_cache_cleanup_processes_all_tenants_with_context_reset(monkeypatch):
    sleep_calls = 0
    current_tenant: str | None = None
    tenant_context_calls: list[str | None] = []
    cleanup_seen_tenants: list[str | None] = []

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise asyncio.CancelledError

    def fake_set_current_tenant(tenant_name: str | None) -> Token[str | None]:
        nonlocal current_tenant
        current_tenant = tenant_name
        tenant_context_calls.append(tenant_name)
        return real_set_current_tenant(tenant_name)

    class FakeCache:
        async def cleanup_expired(self) -> int:
            cleanup_seen_tenants.append(current_tenant)
            return 1

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lifespan_module, "_get_all_tenant_names", lambda: {"tenant-z", "tenant-a"})
    monkeypatch.setattr("framework.database.connection.set_current_tenant", fake_set_current_tenant)
    monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: FakeCache())

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_expired_cache_cleanup()

    assert cleanup_seen_tenants == ["tenant-a", "tenant-z"]
    assert tenant_context_calls == ["tenant-a", "tenant-z"]


@pytest.mark.asyncio
async def test_expired_cache_cleanup_isolates_tenant_errors_and_continues(monkeypatch):
    sleep_calls = 0
    current_tenant: str | None = None
    tenant_context_calls: list[str | None] = []
    cleanup_seen_tenants: list[str | None] = []
    logger_error = Mock()

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise asyncio.CancelledError

    def fake_set_current_tenant(tenant_name: str | None) -> Token[str | None]:
        nonlocal current_tenant
        current_tenant = tenant_name
        tenant_context_calls.append(tenant_name)
        return real_set_current_tenant(tenant_name)

    class FakeCache:
        async def cleanup_expired(self) -> int:
            cleanup_seen_tenants.append(current_tenant)
            if current_tenant == "tenant-b":
                raise RuntimeError("simulated cleanup failure")
            return 1

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lifespan_module, "_get_all_tenant_names", lambda: {"tenant-c", "tenant-a", "tenant-b"})
    monkeypatch.setattr("framework.database.connection.set_current_tenant", fake_set_current_tenant)
    monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: FakeCache())
    monkeypatch.setattr(lifespan_module.logger, "error", logger_error)

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_expired_cache_cleanup()

    assert cleanup_seen_tenants == ["tenant-a", "tenant-b", "tenant-c"]
    assert tenant_context_calls == ["tenant-a", "tenant-b", "tenant-c"]
    assert logger_error.call_count == 1
    assert logger_error.call_args.args == ("Expired cache cleanup error for tenant tenant-b",)


@pytest.mark.asyncio
async def test_outbox_worker_registers_app_slack_turn_handler_before_polling(monkeypatch):
    polled_tenants: list[str] = []

    async def fake_sleep(_seconds: float) -> None:
        raise asyncio.CancelledError

    async def fake_poll_tenant(tenant_name: str) -> int:
        polled_tenants.append(tenant_name)
        return 0

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lifespan_module, "_get_all_tenant_names", lambda: {"tenant-a"})
    monkeypatch.setattr("framework.workers.outbox_worker.poll_tenant", fake_poll_tenant)
    monkeypatch.setattr(http_dispatcher, "_turn_handler_factory", None)

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_outbox_worker()

    assert polled_tenants == ["tenant-a"]
    assert http_dispatcher._turn_handler_factory is not None


@pytest.mark.asyncio
async def test_worker_tenant_discovery_is_cached_for_all_polling_loops(monkeypatch):
    resolver_calls = 0
    to_thread_calls = 0

    def resolve_tenants() -> list[str]:
        nonlocal resolver_calls
        resolver_calls += 1
        return ["tenant-a", "tenant-b"]

    async def to_thread(function):
        nonlocal to_thread_calls
        to_thread_calls += 1
        return function()

    monkeypatch.setattr("framework.bootstrap.startup._database_configured", lambda: True)
    monkeypatch.setattr("framework.tenant_discovery.resolve_business_tenants", resolve_tenants)
    monkeypatch.setattr(lifespan_module.asyncio, "to_thread", to_thread)
    monkeypatch.setattr(
        "framework.database.connection.get_initialized_tenants",
        lambda: {"tenant-from-http"},
    )
    monkeypatch.setattr(lifespan_module, "_discovered_worker_tenant_names", frozenset())
    monkeypatch.setattr(lifespan_module, "_removed_worker_tenant_names", frozenset({"stale-tenant"}))
    monkeypatch.setattr(lifespan_module, "_worker_tenant_discovery_task", None)

    await lifespan_module._initialize_worker_tenant_names()

    for _ in range(10):
        assert lifespan_module._get_all_tenant_names() == {
            "tenant-a",
            "tenant-b",
            "tenant-from-http",
        }

    assert resolver_calls == 1
    assert to_thread_calls == 1
    assert lifespan_module._removed_worker_tenant_names == frozenset()


@pytest.mark.asyncio
async def test_worker_tenant_discovery_times_out(monkeypatch):
    release_discovery = asyncio.Event()
    to_thread_calls = 0

    async def delayed_discovery(function):
        nonlocal to_thread_calls
        to_thread_calls += 1
        await release_discovery.wait()
        return function()

    monkeypatch.setattr("framework.bootstrap.startup._database_configured", lambda: True)
    monkeypatch.setattr("framework.tenant_discovery.resolve_business_tenants", lambda: ["tenant-a"])
    monkeypatch.setattr(lifespan_module.asyncio, "to_thread", delayed_discovery)
    monkeypatch.setattr(lifespan_module, "_WORKER_TENANT_DISCOVERY_TIMEOUT_SECONDS", 0.001)
    monkeypatch.setattr(lifespan_module, "_worker_tenant_discovery_task", None)

    with pytest.raises(TimeoutError):
        await lifespan_module._discover_worker_tenant_names()
    with pytest.raises(TimeoutError):
        await lifespan_module._discover_worker_tenant_names()

    assert to_thread_calls == 1

    release_discovery.set()
    assert await lifespan_module._discover_worker_tenant_names() == frozenset({"tenant-a"})


@pytest.mark.asyncio
async def test_initial_worker_tenant_discovery_failure_starts_empty_and_retries(monkeypatch):
    logger_warning = Mock()

    async def discover() -> frozenset[str]:
        raise OSError("database unavailable")

    monkeypatch.setattr(lifespan_module, "_discover_worker_tenant_names", discover)
    monkeypatch.setattr(lifespan_module, "_discovered_worker_tenant_names", frozenset({"stale-tenant"}))
    monkeypatch.setattr(lifespan_module, "_removed_worker_tenant_names", frozenset({"removed-tenant"}))
    monkeypatch.setattr(lifespan_module.logger, "warning", logger_warning)

    await lifespan_module._initialize_worker_tenant_names()

    assert lifespan_module._discovered_worker_tenant_names == frozenset()
    assert lifespan_module._removed_worker_tenant_names == frozenset()
    logger_warning.assert_called_once_with(
        "Initial worker tenant discovery failed; starting with no cached tenants and retrying",
        event="worker_tenant_discovery_initial_failed",
        exc_info=True,
    )


@pytest.mark.asyncio
async def test_initial_worker_tenant_discovery_rejects_invalid_explicit_config(monkeypatch):
    async def discover() -> frozenset[str]:
        raise ValueError("invalid explicit tenant")

    monkeypatch.setenv("TENANT_NAMES", "invalid tenant!")
    monkeypatch.setattr(lifespan_module, "_discover_worker_tenant_names", discover)

    with pytest.raises(ValueError, match="invalid explicit tenant"):
        await lifespan_module._initialize_worker_tenant_names()


@pytest.mark.asyncio
async def test_initial_worker_tenant_discovery_does_not_mask_programming_errors(monkeypatch):
    async def discover() -> frozenset[str]:
        raise RuntimeError("unexpected resolver defect")

    monkeypatch.setattr(lifespan_module, "_discover_worker_tenant_names", discover)

    with pytest.raises(RuntimeError, match="unexpected resolver defect"):
        await lifespan_module._initialize_worker_tenant_names()


@pytest.mark.asyncio
async def test_worker_tenant_discovery_refreshes_the_shared_cache(monkeypatch):
    sleep_calls = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise asyncio.CancelledError

    async def discover() -> frozenset[str]:
        return frozenset({"tenant-b"})

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lifespan_module, "_discover_worker_tenant_names", discover)
    monkeypatch.setattr(lifespan_module, "_discovered_worker_tenant_names", frozenset({"tenant-a"}))
    monkeypatch.setattr(lifespan_module, "_removed_worker_tenant_names", frozenset())
    monkeypatch.setattr(
        "framework.database.connection.get_initialized_tenants",
        lambda: {"tenant-a", "tenant-from-http"},
    )

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_worker_tenant_discovery()

    assert lifespan_module._discovered_worker_tenant_names == frozenset({"tenant-b"})
    assert lifespan_module._removed_worker_tenant_names == frozenset({"tenant-a"})
    assert lifespan_module._get_all_tenant_names() == {"tenant-b", "tenant-from-http"}


@pytest.mark.asyncio
async def test_worker_tenant_discovery_refresh_retains_last_good_cache(monkeypatch):
    sleep_calls = 0
    logger_warning = Mock()

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise asyncio.CancelledError

    async def discover() -> frozenset[str]:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lifespan_module, "_discover_worker_tenant_names", discover)
    monkeypatch.setattr(lifespan_module, "_discovered_worker_tenant_names", frozenset({"tenant-a"}))
    monkeypatch.setattr(lifespan_module.logger, "warning", logger_warning)

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_worker_tenant_discovery()

    assert lifespan_module._discovered_worker_tenant_names == frozenset({"tenant-a"})
    logger_warning.assert_called_once_with(
        "Worker tenant discovery refresh failed; retaining previous tenants",
        event="worker_tenant_discovery_refresh_failed",
        data={"tenant_count": 1},
        exc_info=True,
    )


@pytest.mark.asyncio
async def test_worker_tenant_discovery_reenables_a_readded_tenant(monkeypatch):
    sleep_calls = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise asyncio.CancelledError

    async def discover() -> frozenset[str]:
        return frozenset({"tenant-a", "tenant-b"})

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lifespan_module, "_discover_worker_tenant_names", discover)
    monkeypatch.setattr(lifespan_module, "_discovered_worker_tenant_names", frozenset({"tenant-b"}))
    monkeypatch.setattr(lifespan_module, "_removed_worker_tenant_names", frozenset({"tenant-a"}))
    monkeypatch.setattr("framework.database.connection.get_initialized_tenants", lambda: {"tenant-a"})

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_worker_tenant_discovery()

    assert lifespan_module._removed_worker_tenant_names == frozenset()
    assert lifespan_module._get_all_tenant_names() == {"tenant-a", "tenant-b"}


@pytest.mark.asyncio
async def test_batch_worker_stops_workers_for_removed_tenants(monkeypatch):
    tenant_snapshots = iter(({"tenant-a", "tenant-b"}, set()))
    sleep_calls = 0
    polled_tenants: list[str] = []
    stopped_tenants: list[str] = []
    capacity_owner_ids: set[int] = set()
    all_shutdowns_started = asyncio.Event()

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise asyncio.CancelledError

    class FakeWorker:
        def __init__(self, *, tenant: str, background_capacity: object) -> None:
            self.tenant = tenant
            capacity_owner_ids.add(id(background_capacity))

        async def poll(self) -> None:
            polled_tenants.append(self.tenant)

        async def shutdown_background_tasks(self) -> None:
            stopped_tenants.append(self.tenant)
            if len(stopped_tenants) == 2:
                all_shutdowns_started.set()
            await asyncio.wait_for(all_shutdowns_started.wait(), timeout=0.1)

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lifespan_module, "_get_all_tenant_names", lambda: next(tenant_snapshots))
    monkeypatch.setattr("framework.workers.batch_worker.BatchJobWorker", FakeWorker)
    monkeypatch.setattr("framework.workers.batch_worker.batch_worker_poll_interval_seconds", lambda: 1)

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_batch_worker()

    assert polled_tenants == ["tenant-a", "tenant-b"]
    assert sorted(stopped_tenants) == ["tenant-a", "tenant-b"]
    assert len(capacity_owner_ids) == 1
