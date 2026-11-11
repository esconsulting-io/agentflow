from __future__ import annotations

import io
import selectors
import subprocess
import threading
import time

import pytest

import framework.tools.sandbox.worker_pool as worker_pool
from framework.tools.sandbox.worker_pool import SandboxWorker, SandboxWorkerPool, WorkerPoolKey

pytestmark = pytest.mark.unit


class _FakeWorker:
    def __init__(self, *, idle_seconds: float) -> None:
        self.last_used = time.monotonic() - idle_seconds
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _TerminableProcess:
    def __init__(self, *, exit_on_terminate: bool = True) -> None:
        self.stdin = io.BytesIO()
        self.stdout = None
        self.terminated = False
        self.killed = False
        self._exit_on_terminate = exit_on_terminate
        self._exited = threading.Event()

    def poll(self) -> int | None:
        return 0 if self._exited.is_set() else None

    def wait(self, timeout: float | None = None) -> int:
        if self._exited.wait(timeout=timeout):
            return 0
        raise subprocess.TimeoutExpired(cmd="fake-deno", timeout=timeout)

    def terminate(self) -> None:
        self.terminated = True
        if self._exit_on_terminate:
            self._exited.set()

    def kill(self) -> None:
        self.killed = True
        self._exited.set()


def _worker_for_process(process) -> SandboxWorker:
    worker = object.__new__(SandboxWorker)
    worker.bundle_dir = "/tmp/fake"
    worker.network_allowlist = ()
    worker._process = process
    worker._lock = threading.Lock()
    worker._stdout_buffer = bytearray()
    worker._stdout_selector = selectors.DefaultSelector()
    worker.last_used = time.monotonic()
    return worker


def _pool_without_background_sweeper(*, idle_ttl: float = 300.0) -> SandboxWorkerPool:
    pool = SandboxWorkerPool()
    pool._stop_eviction.set()
    pool._eviction_thread.join(timeout=2.0)
    pool._idle_ttl = idle_ttl
    return pool


def test_worker_close_terminates_running_process(monkeypatch) -> None:
    monkeypatch.setattr(worker_pool, "_SHUTDOWN_RPC_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(worker_pool, "_TERMINATE_TIMEOUT_SECONDS", 0.01)
    process = _TerminableProcess()
    worker = _worker_for_process(process)

    worker.close()

    assert process.terminated is True
    assert process.killed is False
    assert worker._process is None


def test_worker_close_kills_when_terminate_times_out(monkeypatch) -> None:
    monkeypatch.setattr(worker_pool, "_SHUTDOWN_RPC_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(worker_pool, "_TERMINATE_TIMEOUT_SECONDS", 0.01)
    process = _TerminableProcess(exit_on_terminate=False)
    worker = _worker_for_process(process)

    worker.close()

    assert process.terminated is True
    assert process.killed is True
    assert worker._process is None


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


def test_evict_idle_workers_keeps_active_workers() -> None:
    pool = _pool_without_background_sweeper(idle_ttl=60.0)
    active_key = WorkerPoolKey(tenant_id="tenant-1", source_hash="active", network_allowlist=())
    active_worker = _FakeWorker(idle_seconds=120.0)
    pool._workers = {active_key: active_worker}  # type: ignore[assignment]
    pool._active_workers = {active_key: 1}

    pool._evict_idle_workers()

    assert active_worker.closed is False
    assert active_key in pool._workers


def test_acquire_worker_rejects_capacity_when_all_workers_active() -> None:
    pool = _pool_without_background_sweeper()
    pool._max_workers = 1
    active_key = WorkerPoolKey(tenant_id="tenant-1", source_hash="active", network_allowlist=())
    active_worker = _FakeWorker(idle_seconds=0.0)
    pool._workers = {active_key: active_worker}  # type: ignore[assignment]
    pool._active_workers = {active_key: 1}

    with pytest.raises(RuntimeError, match="at capacity"):
        pool._acquire_worker(
            key=WorkerPoolKey(tenant_id="tenant-1", source_hash="next", network_allowlist=()),
            source="export function next() { return 1; }",
        )

    assert active_worker.closed is False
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
