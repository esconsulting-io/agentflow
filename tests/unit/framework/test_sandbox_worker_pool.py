from __future__ import annotations

import time

import pytest

from framework.tools.sandbox.worker_pool import SandboxWorkerPool, WorkerPoolKey

pytestmark = pytest.mark.unit


class _FakeWorker:
    def __init__(self, *, idle_seconds: float) -> None:
        self.last_used = time.monotonic() - idle_seconds
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _pool_without_background_sweeper(*, idle_ttl: float = 300.0) -> SandboxWorkerPool:
    pool = SandboxWorkerPool()
    pool._stop_eviction.set()
    pool._eviction_thread.join(timeout=2.0)
    pool._idle_ttl = idle_ttl
    return pool


def test_evict_idle_workers_removes_expired_workers() -> None:
    pool = _pool_without_background_sweeper(idle_ttl=60.0)
    expired_key = WorkerPoolKey(tenant_id="tenant-1", source_hash="expired", network_allowlist=())
    active_key = WorkerPoolKey(tenant_id="tenant-1", source_hash="active", network_allowlist=())
    expired_worker = _FakeWorker(idle_seconds=120.0)
    active_worker = _FakeWorker(idle_seconds=5.0)
    pool._workers = {
        expired_key: expired_worker,  # type: ignore[assignment]
        active_key: active_worker,  # type: ignore[assignment]
    }

    pool._evict_idle_workers()

    assert expired_worker.closed is True
    assert active_worker.closed is False
    assert expired_key not in pool._workers
    assert active_key in pool._workers


def test_shutdown_stops_background_eviction_thread() -> None:
    pool = SandboxWorkerPool()
    assert pool._eviction_thread.is_alive()

    pool.shutdown()

    assert pool._stop_eviction.is_set()
    pool._eviction_thread.join(timeout=2.0)
    assert not pool._eviction_thread.is_alive()


def test_worker_pool_keys_differ_by_tenant_for_same_source_hash() -> None:
    key_a = WorkerPoolKey(tenant_id="tenant-a", source_hash="shared", network_allowlist=())
    key_b = WorkerPoolKey(tenant_id="tenant-b", source_hash="shared", network_allowlist=())

    assert key_a != key_b


def test_invoke_rejects_missing_tenant_id() -> None:
    pool = _pool_without_background_sweeper()

    with pytest.raises(ValueError, match="tenant_id is required"):
        pool.invoke(
            tenant_id="",
            source="export function x() { return 1; }",
            source_hash="abc123",
            export_name="x",
            args={},
            param_names=[],
            network_allowlist=(),
            timeout=1.0,
        )
