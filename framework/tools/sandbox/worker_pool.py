"""Long-lived Deno sandbox worker pool."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any
import uuid

from framework.logging.enhanced_logger import get_logger
from framework.tools.sandbox.bundle import materialize_sandbox_bundle
from framework.tools.sandbox.deno_argv import build_deno_run_argv
from framework.tools.sandbox.host_bridge import SandboxHostBridge

logger = get_logger()

_POOL_LOCK = threading.Lock()
_POOL: SandboxWorkerPool | None = None
_TERMINATE_TIMEOUT_SECONDS = 2.0


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return int(raw)


@dataclass(frozen=True)
class WorkerPoolKey:
    tenant_id: str
    source_hash: str
    network_allowlist: tuple[str, ...]


class SandboxWorker:
    """One long-lived ``deno run --daemon`` subprocess."""

    def __init__(self, *, bundle_dir: str, network_allowlist: tuple[str, ...]) -> None:
        self.bundle_dir = bundle_dir
        self.network_allowlist = network_allowlist
        self._process: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self.last_used = time.monotonic()
        self._start()

    def _start(self) -> None:
        argv = build_deno_run_argv(bundle_dir=self.bundle_dir, network_allowlist=self.network_allowlist, daemon=True)
        self._process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def close(self) -> None:
        with self._lock:
            process = self._process
            self._process = None
        if process is None:
            return
        if process.poll() is None:
            with contextlib.suppress(Exception):
                self._rpc({"method": "shutdown"}, timeout=1.0)
            process.terminate()
            try:
                process.wait(timeout=_TERMINATE_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()

    @staticmethod
    def _write_process_message(process: subprocess.Popen[str], payload: dict[str, Any]) -> None:
        if process.stdin is None:
            raise RuntimeError("Sandbox worker stdin is unavailable")
        process.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        process.stdin.flush()

    def _write_message(self, payload: dict[str, Any]) -> None:
        process = self._process
        if process is None:
            raise RuntimeError("Sandbox worker stdio is unavailable")
        self._write_process_message(process, payload)

    def _read_message(self, *, timeout: float) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdout is None:
            raise RuntimeError("Sandbox worker stdio is unavailable")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = process.stdout.readline()
            if not line:
                raise RuntimeError("Sandbox worker closed stdout")
            data = json.loads(line)
            if isinstance(data, dict):
                return data
        raise TimeoutError("Sandbox worker RPC timed out")

    def _handle_host_message(self, message: dict[str, Any], host_bridge: SandboxHostBridge) -> None:
        host_id = message.get("host_id")
        if not isinstance(host_id, str) or not host_id:
            raise RuntimeError("Sandbox host message is missing host_id")
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        try:
            result = host_bridge.handle(str(method), params)
            self._write_message({"type": "host_response", "host_id": host_id, "ok": True, "result": result})
        except Exception as exc:  # noqa: BLE001
            self._write_message(
                {
                    "type": "host_response",
                    "host_id": host_id,
                    "ok": False,
                    "error": str(exc),
                }
            )

    def _rpc(
        self,
        payload: dict[str, Any],
        *,
        timeout: float,
        host_bridge: SandboxHostBridge | None = None,
    ) -> dict[str, Any]:
        process = self._process
        if process is None or process.poll() is not None:
            raise RuntimeError("Sandbox worker is not running")
        if process.stdin is None or process.stdout is None:
            raise RuntimeError("Sandbox worker stdio is unavailable")
        request_id = str(uuid.uuid4())
        message = {**payload, "id": request_id}
        with self._lock:
            self._write_message(message)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                data = self._read_message(timeout=deadline - time.monotonic())
                if data.get("type") == "host" and host_bridge is not None:
                    self._handle_host_message(data, host_bridge)
                    continue
                if data.get("id") != request_id:
                    continue
                if not data.get("ok", False):
                    error = data.get("error") or "Sandbox worker request failed"
                    raise RuntimeError(str(error))
                return data
        raise TimeoutError("Sandbox worker RPC timed out")

    def invoke(
        self,
        *,
        export_name: str,
        args: dict[str, Any],
        param_names: list[str],
        network_allowlist: tuple[str, ...],
        timeout: float,
        host_bridge: SandboxHostBridge | None = None,
    ) -> Any:
        self.last_used = time.monotonic()
        response = self._rpc(
            {
                "method": "invoke",
                "params": {
                    "export_name": export_name,
                    "args": args,
                    "param_names": param_names,
                    "network_allowlist": list(network_allowlist),
                },
            },
            timeout=timeout,
            host_bridge=host_bridge,
        )
        return response.get("result")


class SandboxWorkerPool:
    """Reuse warm Deno workers keyed by tenant + source hash + network permissions."""

    def __init__(self) -> None:
        self._workers: dict[WorkerPoolKey, SandboxWorker] = {}
        self._bundle_dirs: dict[str, str] = {}
        self._active_workers: dict[WorkerPoolKey, int] = {}
        self._lock = threading.Lock()
        self._active_condition = threading.Condition(self._lock)
        self._shutting_down = False
        self._max_workers = _env_int("SANDBOX_MAX_WORKERS", 20)
        self._idle_ttl = float(_env_int("SANDBOX_WORKER_IDLE_TTL_SECONDS", 300))
        self._evict_interval = float(_env_int("SANDBOX_WORKER_EVICT_INTERVAL_SECONDS", 60))
        self._stop_eviction = threading.Event()
        self._eviction_thread = threading.Thread(
            target=self._eviction_loop,
            name="sandbox-worker-eviction",
            daemon=True,
        )
        self._eviction_thread.start()

    def _eviction_loop(self) -> None:
        while not self._stop_eviction.wait(self._evict_interval):
            try:
                with self._lock:
                    self._evict_idle_workers()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Sandbox worker idle eviction sweep failed: {exc}")

    def _materialize_bundle(self, *, source: str, source_hash: str) -> str:
        cached = self._bundle_dirs.get(source_hash)
        if cached and os.path.isdir(cached):
            return cached
        bundle_dir = tempfile.mkdtemp(prefix=f"agentflow-sandbox-{source_hash[:8]}-")
        materialize_sandbox_bundle(bundle_dir=bundle_dir, source=source)
        self._bundle_dirs[source_hash] = bundle_dir
        return bundle_dir

    def _evict_idle_workers(self) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, worker in self._workers.items()
            if key not in self._active_workers and now - worker.last_used > self._idle_ttl
        ]
        for key in expired:
            worker = self._workers.pop(key, None)
            if worker is not None:
                worker.close()
        if expired:
            logger.info(
                f"Evicted {len(expired)} idle sandbox worker(s)",
                event="sandbox_worker_idle_eviction",
                data={"evicted": len(expired), "remaining": len(self._workers)},
            )

    def _acquire_worker(
        self,
        *,
        key: WorkerPoolKey,
        source: str,
    ) -> SandboxWorker:
        self._evict_idle_workers()
        worker = self._workers.get(key)
        if worker is not None and worker._process is not None and worker._process.poll() is None:
            return worker
        if len(self._workers) >= self._max_workers:
            evictable = [item for item in self._workers if item not in self._active_workers]
            if not evictable:
                raise RuntimeError("Sandbox worker pool is at capacity")
            oldest_key = min(evictable, key=lambda item: self._workers[item].last_used)
            self._workers.pop(oldest_key).close()
        bundle_dir = self._materialize_bundle(source=source, source_hash=key.source_hash)
        worker = SandboxWorker(bundle_dir=bundle_dir, network_allowlist=key.network_allowlist)
        self._workers[key] = worker
        return worker

    def _mark_active(self, key: WorkerPoolKey) -> None:
        self._active_workers[key] = self._active_workers.get(key, 0) + 1

    def _mark_inactive(self, key: WorkerPoolKey) -> None:
        count = self._active_workers.get(key, 0)
        if count <= 1:
            self._active_workers.pop(key, None)
        else:
            self._active_workers[key] = count - 1
        if not self._active_workers:
            self._active_condition.notify_all()

    def invoke(
        self,
        *,
        tenant_id: str,
        source: str,
        source_hash: str,
        export_name: str,
        args: dict[str, Any],
        param_names: list[str],
        network_allowlist: list[str] | tuple[str, ...],
        timeout: float,
        host_bridge: SandboxHostBridge | None = None,
    ) -> Any:
        resolved_tenant_id = _require_tenant_id(tenant_id)
        hosts = tuple(host.strip().lower() for host in network_allowlist if host.strip())
        key = WorkerPoolKey(tenant_id=resolved_tenant_id, source_hash=source_hash, network_allowlist=hosts)
        with self._active_condition:
            if self._shutting_down:
                raise RuntimeError("Sandbox worker pool is shutting down")
            # Acquisition and active marking share the shutdown condition lock:
            # shutdown() cannot close a just-acquired worker before it is counted.
            worker = self._acquire_worker(
                key=key,
                source=source,
            )
            self._mark_active(key)
        try:
            return worker.invoke(
                export_name=export_name,
                args=args,
                param_names=param_names,
                network_allowlist=hosts,
                timeout=timeout,
                host_bridge=host_bridge,
            )
        finally:
            with self._active_condition:
                self._mark_inactive(key)

    def shutdown(self) -> None:
        with self._active_condition:
            self._shutting_down = True
        self._stop_eviction.set()
        if self._eviction_thread.is_alive():
            self._eviction_thread.join(timeout=2.0)
        with self._active_condition:
            while self._active_workers:
                self._active_condition.wait(timeout=0.1)
            workers = list(self._workers.values())
            self._workers.clear()
            bundle_dirs = list(self._bundle_dirs.values())
            self._bundle_dirs.clear()
        for worker in workers:
            worker.close()
        for bundle_dir in bundle_dirs:
            shutil.rmtree(bundle_dir, ignore_errors=True)


def _require_tenant_id(tenant_id: str | None) -> str:
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id is required for sandbox worker pool invocation")
    return tenant_id.strip()


def get_sandbox_worker_pool() -> SandboxWorkerPool:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = SandboxWorkerPool()
        return _POOL


async def shutdown_sandbox_worker_pool() -> None:
    global _POOL
    with _POOL_LOCK:
        pool = _POOL
        _POOL = None
    if pool is not None:
        await asyncio.to_thread(pool.shutdown)


__all__ = ["SandboxWorkerPool", "get_sandbox_worker_pool", "shutdown_sandbox_worker_pool"]
