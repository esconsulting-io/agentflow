"""Long-lived Deno sandbox worker pool."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import json
import os
import selectors
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any
import uuid

from framework.database.base import parse_env_int
from framework.logging.enhanced_logger import get_logger
from framework.tools.sandbox.bundle import materialize_sandbox_bundle
from framework.tools.sandbox.deno_argv import build_deno_run_argv
from framework.tools.sandbox.host_bridge import SandboxHostBridge

logger = get_logger()

_POOL_LOCK = threading.Lock()
_POOL: SandboxWorkerPool | None = None
_TERMINATE_TIMEOUT_SECONDS = 2.0
_SHUTDOWN_RPC_TIMEOUT_SECONDS = 1.0
_STDOUT_READ_CHUNK_BYTES = 65536


class SandboxWorkerTimeoutError(TimeoutError):
    """A sandbox worker RPC exceeded its deadline; the worker process was killed."""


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
        self._lock = threading.Lock()
        self._stdout_buffer = bytearray()
        self.last_used = time.monotonic()
        argv = build_deno_run_argv(bundle_dir=self.bundle_dir, network_allowlist=self.network_allowlist, daemon=True)
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        if process.stdout is None:
            raise RuntimeError("Sandbox worker stdout pipe was not created")
        self._process: subprocess.Popen[bytes] | None = process
        self._stdout_selector = selectors.DefaultSelector()
        self._stdout_selector.register(process.stdout, selectors.EVENT_READ)

    def close(self) -> None:
        """Ask the worker to exit, then terminate (and finally kill) the process."""
        with self._lock:
            process = self._process
            if process is not None and process.poll() is None:
                with contextlib.suppress(OSError):
                    self._write_message({"method": "shutdown", "id": str(uuid.uuid4())})
            self._process = None
            self._stdout_selector.close()
        if process is None:
            return
        try:
            process.wait(timeout=_SHUTDOWN_RPC_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=_TERMINATE_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def _kill(self) -> None:
        """Kill the worker process; the caller holds ``_lock``."""
        process = self._process
        self._process = None
        self._stdout_selector.close()
        if process is None:
            return
        process.kill()
        process.wait()

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _write_message(self, payload: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise RuntimeError("Sandbox worker stdio is unavailable")
        process.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        process.stdin.flush()

    def _read_message(self, *, deadline: float) -> dict[str, Any]:
        """Return the next JSON object line from the worker, waiting no later than ``deadline``."""
        process = self._process
        if process is None or process.stdout is None:
            raise RuntimeError("Sandbox worker stdio is unavailable")
        stdout_fd = process.stdout.fileno()
        while True:
            newline_index = self._stdout_buffer.find(b"\n")
            if newline_index >= 0:
                line = bytes(self._stdout_buffer[:newline_index])
                del self._stdout_buffer[: newline_index + 1]
                if not line.strip():
                    continue
                data = json.loads(line)
                if not isinstance(data, dict):
                    raise RuntimeError(f"Sandbox worker sent a non-object message: {line[:200]!r}")
                return data
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._stdout_selector.select(timeout=remaining):
                raise SandboxWorkerTimeoutError("Sandbox worker RPC timed out")
            chunk = os.read(stdout_fd, _STDOUT_READ_CHUNK_BYTES)
            if not chunk:
                raise RuntimeError("Sandbox worker closed stdout")
            self._stdout_buffer.extend(chunk)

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
        """Send one request and wait for its response; a missed deadline kills the worker."""
        request_id = str(uuid.uuid4())
        message = {**payload, "id": request_id}
        with self._lock:
            deadline = time.monotonic() + timeout
            process = self._process
            if process is None or process.poll() is not None:
                raise RuntimeError("Sandbox worker is not running")
            try:
                self._write_message(message)
                while True:
                    data = self._read_message(deadline=deadline)
                    if data.get("type") == "host" and host_bridge is not None:
                        self._handle_host_message(data, host_bridge)
                        continue
                    if data.get("id") != request_id:
                        continue
                    if not data.get("ok", False):
                        error = data.get("error") or "Sandbox worker request failed"
                        raise RuntimeError(str(error))
                    return data
            except SandboxWorkerTimeoutError:
                self._kill()
                raise SandboxWorkerTimeoutError(f"Sandbox worker RPC timed out after {timeout} seconds") from None

    def invoke(
        self,
        *,
        export_name: str,
        args: dict[str, Any],
        param_names: list[str],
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
                    "network_allowlist": list(self.network_allowlist),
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
        self._max_workers = parse_env_int("SANDBOX_MAX_WORKERS", 20, minimum=1)
        self._idle_ttl = float(parse_env_int("SANDBOX_WORKER_IDLE_TTL_SECONDS", 300, minimum=1))
        self._evict_interval = float(parse_env_int("SANDBOX_WORKER_EVICT_INTERVAL_SECONDS", 60, minimum=1))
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
        if worker is not None and worker.is_running():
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
                timeout=timeout,
                host_bridge=host_bridge,
            )
        finally:
            with self._active_condition:
                self._mark_inactive(key)
                if self._workers.get(key) is worker and not worker.is_running():
                    del self._workers[key]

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


__all__ = ["SandboxWorkerPool", "SandboxWorkerTimeoutError", "get_sandbox_worker_pool", "shutdown_sandbox_worker_pool"]
