"""Unit tests for lifespan background worker loops."""

import asyncio
from contextvars import Token
from unittest.mock import Mock

import pytest

from app import lifespan as lifespan_module
from framework.database.connection import set_current_tenant as real_set_current_tenant
from framework.slack import http_dispatcher

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
async def test_scheduled_wake_worker_polls_each_tenant_with_worker_context(monkeypatch):
    events: list[tuple[str, str]] = []

    async def fake_sleep(_seconds: float) -> None:
        raise asyncio.CancelledError

    class FakeScheduledWakeWorker:
        poll_interval = 1

        def __init__(self, tenant: str):
            self.tenant = tenant

        async def setup(self) -> None:
            events.append(("setup", self.tenant))

        async def poll(self) -> None:
            events.append(("poll", self.tenant))

        async def teardown(self) -> None:
            events.append(("teardown", self.tenant))

    monkeypatch.setattr(lifespan_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lifespan_module, "_get_all_tenant_names", lambda: {"tenant-b", "tenant-a"})
    monkeypatch.setattr(
        "framework.workers.scheduled_wake_worker.ScheduledWakeWorker",
        FakeScheduledWakeWorker,
    )

    with pytest.raises(asyncio.CancelledError):
        await lifespan_module._run_scheduled_wake_worker()

    assert events == [
        ("setup", "tenant-a"),
        ("poll", "tenant-a"),
        ("teardown", "tenant-a"),
        ("setup", "tenant-b"),
        ("poll", "tenant-b"),
        ("teardown", "tenant-b"),
    ]
