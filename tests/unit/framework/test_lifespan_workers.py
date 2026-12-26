"""Unit tests for lifespan background worker loops."""

import asyncio
from contextvars import Token
from unittest.mock import Mock

import pytest

from agentflow_core.app import lifespan as lifespan_module
from agentflow_core.database.connection import set_current_tenant as real_set_current_tenant


def _worker_tenants_are(monkeypatch: pytest.MonkeyPatch, *snapshots: set[str]) -> None:
    """Serve each worker pass the next tenant set through the real cache: nothing discovered, all initialized here."""
    remaining = iter(snapshots)
    monkeypatch.setattr(lifespan_module._worker_tenants, "discovered", frozenset())
    monkeypatch.setattr(lifespan_module._worker_tenants, "removed", frozenset())
    monkeypatch.setattr("agentflow_core.app.lifespan.get_initialized_tenants", lambda: next(remaining))


def _tenant_resolution(monkeypatch: pytest.MonkeyPatch, resolve) -> None:
    """Back worker tenant discovery with *resolve*, the public business-tenant resolver it runs off the loop."""
    monkeypatch.setattr("agentflow_core.app.lifespan.database_configured", lambda: True)
    monkeypatch.setattr("agentflow_core.app.lifespan.resolve_business_tenants", resolve)
    monkeypatch.setattr(lifespan_module._worker_tenants, "task", None)


def _raise(error: Exception):
    def resolve() -> list[str]:
        raise error

    return resolve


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
    _worker_tenants_are(monkeypatch, {"tenant-z", "tenant-a"})
    monkeypatch.setattr("agentflow_core.database.connection.set_current_tenant", fake_set_current_tenant)
    monkeypatch.setattr("agentflow_core.app.middleware.auth.tenant.set_current_tenant", fake_set_current_tenant)
    monkeypatch.setattr("agentflow_core.tools.result_cache.get_result_cache", lambda: FakeCache())
    monkeypatch.setattr("agentflow_core.app.lifespan.get_result_cache", lambda: FakeCache())

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_expired_cache_cleanup()

    assert cleanup_seen_tenants == ["tenant-a", "tenant-z"]
    assert tenant_context_calls == ["tenant-a", "tenant-z"]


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
    _worker_tenants_are(monkeypatch, {"tenant-c", "tenant-a", "tenant-b"})
    monkeypatch.setattr("agentflow_core.database.connection.set_current_tenant", fake_set_current_tenant)
    monkeypatch.setattr("agentflow_core.app.middleware.auth.tenant.set_current_tenant", fake_set_current_tenant)
    monkeypatch.setattr("agentflow_core.tools.result_cache.get_result_cache", lambda: FakeCache())
    monkeypatch.setattr("agentflow_core.app.lifespan.get_result_cache", lambda: FakeCache())
    monkeypatch.setattr(lifespan_module.logger, "error", logger_error)

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_expired_cache_cleanup()

    assert cleanup_seen_tenants == ["tenant-a", "tenant-b", "tenant-c"]
    assert tenant_context_calls == ["tenant-a", "tenant-b", "tenant-c"]
    assert logger_error.call_count == 1
    assert logger_error.call_args.args == ("Worker poll failed for tenant",)
    assert logger_error.call_args.kwargs["event"] == "worker.poll.tenant_failed"
    assert logger_error.call_args.kwargs["data"] == {
        "worker": "workers.expired_cache_cleanup",
        "tenant": "tenant-b",
        "error_type": "RuntimeError",
    }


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

    monkeypatch.setattr("agentflow_core.bootstrap.startup.database_configured", lambda: True)
    monkeypatch.setattr("agentflow_core.app.asgi.database_configured", lambda: True)
    monkeypatch.setattr("agentflow_core.app.lifespan.database_configured", lambda: True)
    monkeypatch.setattr("agentflow_core.tenant_discovery.resolve_business_tenants", resolve_tenants)
    monkeypatch.setattr("agentflow_core.app.lifespan.resolve_business_tenants", resolve_tenants)
    monkeypatch.setattr(lifespan_module.asyncio, "to_thread", to_thread)
    monkeypatch.setattr(
        "agentflow_core.database.connection.get_initialized_tenants",
        lambda: {"tenant-from-http"},
    )
    monkeypatch.setattr(
        "agentflow_core.app.lifespan.get_initialized_tenants",
        lambda: {"tenant-from-http"},
    )
    monkeypatch.setattr(lifespan_module._worker_tenants, "discovered", frozenset())
    monkeypatch.setattr(lifespan_module._worker_tenants, "removed", frozenset({"stale-tenant"}))
    monkeypatch.setattr(lifespan_module._worker_tenants, "task", None)

    await lifespan_module._initialize_worker_tenant_names()

    for _ in range(10):
        assert lifespan_module._get_all_tenant_names() == {
            "tenant-a",
            "tenant-b",
            "tenant-from-http",
        }

    assert resolver_calls == 1
    assert to_thread_calls == 1
    assert lifespan_module._worker_tenants.removed == frozenset()


async def test_worker_tenant_discovery_times_out(monkeypatch):
    release_discovery = asyncio.Event()
    to_thread_calls = 0

    async def delayed_discovery(function):
        nonlocal to_thread_calls
        to_thread_calls += 1
        await release_discovery.wait()
        return function()

    monkeypatch.setattr("agentflow_core.bootstrap.startup.database_configured", lambda: True)
    monkeypatch.setattr("agentflow_core.app.asgi.database_configured", lambda: True)
    monkeypatch.setattr("agentflow_core.app.lifespan.database_configured", lambda: True)
    monkeypatch.setattr("agentflow_core.tenant_discovery.resolve_business_tenants", lambda: ["tenant-a"])
    monkeypatch.setattr("agentflow_core.app.lifespan.resolve_business_tenants", lambda: ["tenant-a"])
    monkeypatch.setattr(lifespan_module.asyncio, "to_thread", delayed_discovery)
    monkeypatch.setattr(lifespan_module, "WORKER_TENANT_DISCOVERY_TIMEOUT_SECONDS", 0.001)
    monkeypatch.setattr(lifespan_module._worker_tenants, "task", None)

    with pytest.raises(TimeoutError):
        await lifespan_module._discover_worker_tenant_names()
    with pytest.raises(TimeoutError):
        await lifespan_module._discover_worker_tenant_names()

    assert to_thread_calls == 1

    release_discovery.set()
    assert await lifespan_module._discover_worker_tenant_names() == frozenset({"tenant-a"})


async def test_initial_worker_tenant_discovery_failure_starts_empty_and_retries(monkeypatch):
    logger_warning = Mock()

    _tenant_resolution(monkeypatch, _raise(OSError("database unavailable")))
    monkeypatch.setattr(lifespan_module._worker_tenants, "discovered", frozenset({"stale-tenant"}))
    monkeypatch.setattr(lifespan_module._worker_tenants, "removed", frozenset({"removed-tenant"}))
    monkeypatch.setattr(lifespan_module.logger, "warning", logger_warning)

    await lifespan_module._initialize_worker_tenant_names()

    assert lifespan_module._worker_tenants.discovered == frozenset()
    assert lifespan_module._worker_tenants.removed == frozenset()
    logger_warning.assert_called_once_with(
        "Initial worker tenant discovery failed; starting with no cached tenants and retrying",
        event="worker_tenant_discovery_initial_failed",
        exc_info=True,
    )


async def test_initial_worker_tenant_discovery_rejects_invalid_explicit_config(monkeypatch):
    monkeypatch.setenv("TENANT_NAMES", "invalid tenant!")
    _tenant_resolution(monkeypatch, _raise(ValueError("invalid explicit tenant")))

    with pytest.raises(ValueError, match="invalid explicit tenant"):
        await lifespan_module._initialize_worker_tenant_names()


async def test_initial_worker_tenant_discovery_does_not_mask_programming_errors(monkeypatch):
    _tenant_resolution(monkeypatch, _raise(RuntimeError("unexpected resolver defect")))

    with pytest.raises(RuntimeError, match="unexpected resolver defect"):
        await lifespan_module._initialize_worker_tenant_names()


async def test_worker_tenant_discovery_refreshes_the_shared_cache(monkeypatch):
    sleep_calls = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    _tenant_resolution(monkeypatch, lambda: ["tenant-b"])
    monkeypatch.setattr(lifespan_module._worker_tenants, "discovered", frozenset({"tenant-a"}))
    monkeypatch.setattr(lifespan_module._worker_tenants, "removed", frozenset())
    monkeypatch.setattr(
        "agentflow_core.database.connection.get_initialized_tenants",
        lambda: {"tenant-a", "tenant-from-http"},
    )
    monkeypatch.setattr(
        "agentflow_core.app.lifespan.get_initialized_tenants",
        lambda: {"tenant-a", "tenant-from-http"},
    )

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_worker_tenant_discovery()

    assert lifespan_module._worker_tenants.discovered == frozenset({"tenant-b"})
    assert lifespan_module._worker_tenants.removed == frozenset({"tenant-a"})
    assert lifespan_module._get_all_tenant_names() == {"tenant-b", "tenant-from-http"}


async def test_worker_tenant_discovery_refresh_retains_last_good_cache(monkeypatch):
    sleep_calls = 0
    logger_warning = Mock()

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    _tenant_resolution(monkeypatch, _raise(RuntimeError("database unavailable")))
    monkeypatch.setattr(lifespan_module._worker_tenants, "discovered", frozenset({"tenant-a"}))
    monkeypatch.setattr(lifespan_module.logger, "warning", logger_warning)

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_worker_tenant_discovery()

    assert lifespan_module._worker_tenants.discovered == frozenset({"tenant-a"})
    logger_warning.assert_called_once_with(
        "Worker tenant discovery refresh failed",
        event="worker_tenant_discovery_refresh_failed",
        data={"tenant_count": 1},
        exc_info=True,
    )


async def test_worker_tenant_discovery_reenables_a_readded_tenant(monkeypatch):
    sleep_calls = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    _tenant_resolution(monkeypatch, lambda: ["tenant-a", "tenant-b"])
    monkeypatch.setattr(lifespan_module._worker_tenants, "discovered", frozenset({"tenant-b"}))
    monkeypatch.setattr(lifespan_module._worker_tenants, "removed", frozenset({"tenant-a"}))
    monkeypatch.setattr("agentflow_core.database.connection.get_initialized_tenants", lambda: {"tenant-a"})
    monkeypatch.setattr("agentflow_core.app.lifespan.get_initialized_tenants", lambda: {"tenant-a"})

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_worker_tenant_discovery()

    assert lifespan_module._worker_tenants.removed == frozenset()
    assert lifespan_module._get_all_tenant_names() == {"tenant-a", "tenant-b"}


async def test_batch_worker_stops_workers_for_removed_tenants(monkeypatch):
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

        async def shutdown_background_tasks(self, *, drain_seconds: float = 0.0) -> None:
            assert drain_seconds == 0.0, "Tenant removal must not continue running work"
            stopped_tenants.append(self.tenant)
            if len(stopped_tenants) == 2:
                all_shutdowns_started.set()
            await asyncio.wait_for(all_shutdowns_started.wait(), timeout=0.1)

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    _worker_tenants_are(monkeypatch, {"tenant-a", "tenant-b"}, set())
    monkeypatch.setattr("agentflow_core.workers.batch_worker.BatchJobWorker", FakeWorker)
    monkeypatch.setattr("agentflow_core.app.lifespan.BatchJobWorker", FakeWorker)
    monkeypatch.setattr("agentflow_core.workers.batch_worker.batch_worker_poll_interval_seconds", lambda: 1)
    monkeypatch.setattr("agentflow_core.app.lifespan.batch_worker_poll_interval_seconds", lambda: 1)

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_batch_worker()

    assert polled_tenants == ["tenant-a", "tenant-b"]
    assert sorted(stopped_tenants) == ["tenant-a", "tenant-b"]
    assert len(capacity_owner_ids) == 1


async def test_extension_roster_removals_cannot_be_resurrected_by_initialized_pools(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_TENANT_DISCOVERY_PROVIDER", "installation:tenants")
    _tenant_resolution(monkeypatch, lambda: ["new_site"])
    monkeypatch.setattr(lifespan_module._worker_tenants, "discovered", frozenset({"removed_site"}))
    monkeypatch.setattr(lifespan_module._worker_tenants, "removed", frozenset())
    monkeypatch.setattr("agentflow_core.app.lifespan.get_initialized_tenants", lambda: {"removed_site", "unadmitted"})
    await lifespan_module._refresh_worker_tenant_names()
    assert lifespan_module._get_all_tenant_names() == {"new_site"}


async def test_extension_roster_failure_pauses_work_instead_of_using_stale_admission(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_TENANT_DISCOVERY_PROVIDER", "installation:tenants")
    _tenant_resolution(monkeypatch, _raise(OSError("registry unavailable")))
    monkeypatch.setattr(lifespan_module._worker_tenants, "discovered", frozenset({"old_site"}))
    monkeypatch.setattr(lifespan_module._worker_tenants, "removed", frozenset())
    monkeypatch.setattr("agentflow_core.app.lifespan.get_initialized_tenants", lambda: {"old_site"})
    await lifespan_module._refresh_worker_tenant_names()
    assert lifespan_module._get_all_tenant_names() == set()


async def test_process_shutdown_allows_inflight_reply_to_finish(monkeypatch):
    """A deployment between saving an answer and delivering it must not leave a link-only Slack thread."""
    ready = asyncio.Event()
    deliver = asyncio.Event()
    posted = []

    async def reply():
        ready.set()
        await deliver.wait()
        posted.append("PINE-482")

    async def poll(worker):
        assert worker._dispatch_background_job(
            job_id="reply", operation="slack_turn", awaitable_factory=reply, claim_generation=0
        )

    async def run_one_pass(poller, _tenants):
        await poller.poll("tenant-a")
        await ready.wait()
        # Wake the blocked sender on the next loop iteration as the poller shuts down.
        asyncio.get_running_loop().call_soon(deliver.set)
        raise asyncio.CancelledError

    monkeypatch.setattr(lifespan_module.BatchJobWorker, "poll", poll)
    monkeypatch.setattr(lifespan_module, "run_per_tenant_poller", run_one_pass)
    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_batch_worker()
    assert posted == ["PINE-482"]
