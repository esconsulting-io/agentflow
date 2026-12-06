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

from config import environment as envvars
from framework.database.base import parse_env_int
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_known_secrets
from framework.tools.sandbox.bundle import materialize_sandbox_bundle
from framework.tools.sandbox.deno_argv import build_deno_python_argv, build_deno_run_argv
from framework.tools.sandbox.host_bridge import SandboxHostBridge
from framework.tools.sandbox.pyodide_assets import require_pyodide_dir

logger = get_logger()

_POOL_LOCK = threading.Lock()
_POOL: SandboxWorkerPool | None = None
_TERMINATE_TIMEOUT_SECONDS = 2.0
_SHUTDOWN_RPC_TIMEOUT_SECONDS = 1.0
_STDOUT_READ_CHUNK_BYTES = 65536
_STARTUP_STDERR_MAX_BYTES = 4096
_WASM32_ADDRESS_SPACE_MB = 4096
# Host variables a worker process inherits: Deno's cache location, TLS trust and egress proxy settings, and locale.
# Everything else (credentials, database URLs, loader variables such as LD_LIBRARY_PATH) stays out of the worker.
_WORKER_ENVIRONMENT_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "DENO_DIR",
        "XDG_CACHE_HOME",
        "DENO_TLS_CA_STORE",
        "DENO_CERT",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)


class SandboxWorkerTimeoutError(TimeoutError):
    """A sandbox worker RPC exceeded its deadline; the worker process was killed."""


class SandboxWorkerProtocolError(RuntimeError):
    """A sandbox worker wrote a line that is not a JSON object; the worker process was killed."""


@dataclass(frozen=True)
class WorkerPoolKey:
    tenant_id: str
    source_hash: str
    network_allowlist: tuple[str, ...]


def worker_environment() -> dict[str, str]:
    """The environment a sandbox worker process starts with: only ``_WORKER_ENVIRONMENT_KEYS`` from the host."""
    return {key: value for key, value in envvars.process_environment().items() if key in _WORKER_ENVIRONMENT_KEYS}


class SandboxWorker:
    """One long-lived ``deno run --daemon`` subprocess."""

    def __init__(self, *, argv: list[str], network_allowlist: tuple[str, ...], announces_ready: bool) -> None:
        self.network_allowlist = network_allowlist
        self._lock = threading.Lock()
        self._stdout_buffer = bytearray()
        self._ready = not announces_ready
        # Warm modules can retain credentials between invocations. Keep coverage
        # for this tenant/source worker's lifetime, under the same RPC lock.
        self._resolved_secrets: set[str] = set()
        self.last_used = time.monotonic()
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=worker_environment(),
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

    def discard(self) -> None:
        """Kill the worker immediately; used for single-use workers that hold no state worth draining."""
        with self._lock:
            self._kill()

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
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    data = None
                if not isinstance(data, dict):
                    raise SandboxWorkerProtocolError(f"Sandbox worker sent a non-object message: {line[:200]!r}")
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
            self._resolved_secrets.update(host_bridge.resolved_secrets)
            self._write_message({"type": "host_response", "host_id": host_id, "ok": True, "result": result})
        except Exception as exc:  # noqa: BLE001 - return host-call failures through the isolated worker protocol
            self._resolved_secrets.update(host_bridge.resolved_secrets)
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
                    data["result"] = redact_known_secrets(data.get("result"), self._resolved_secrets)
                    return data
            except SandboxWorkerTimeoutError:
                self._kill()
                raise SandboxWorkerTimeoutError(f"Sandbox worker RPC timed out after {timeout} seconds") from None
            except SandboxWorkerProtocolError as exc:
                self._kill()
                raise SandboxWorkerProtocolError(redact_known_secrets(str(exc), self._resolved_secrets)) from None
            except Exception as exc:  # noqa: BLE001 - worker diagnostics cross the public tool boundary
                raise RuntimeError(redact_known_secrets(str(exc), self._resolved_secrets)) from None

    def ensure_ready(self, *, timeout: float) -> None:
        """Wait for the worker's ``ready`` announcement; a worker that misses ``timeout`` or exits is killed."""
        with self._lock:
            if self._ready:
                return
            process = self._process
            if process is None or process.poll() is not None:
                raise RuntimeError("Sandbox worker is not running")
            try:
                message = self._read_message(deadline=time.monotonic() + timeout)
            except SandboxWorkerTimeoutError:
                self._kill()
                raise SandboxWorkerTimeoutError(
                    f"Sandbox worker did not become ready within {timeout} seconds"
                ) from None
            except (RuntimeError, OSError) as exc:
                self._kill()
                raise RuntimeError(f"Sandbox worker failed to start: {exc}; stderr: {_stderr_tail(process)}") from exc
            if message.get("type") != "ready":
                self._kill()
                raise SandboxWorkerProtocolError(f"Sandbox worker sent {message!r} before announcing ready")
            self._ready = True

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

    def run_python(self, *, params: dict[str, Any], timeout: float) -> Any:
        self.last_used = time.monotonic()
        response = self._rpc({"method": "run_python", "params": params}, timeout=timeout)
        return response.get("result")


def _stderr_tail(process: subprocess.Popen[bytes]) -> str:
    """Return the end of an exited worker's stderr for startup diagnostics."""
    if process.stderr is None:
        return ""
    data = process.stderr.read()
    return data[-_STARTUP_STDERR_MAX_BYTES:].decode("utf-8", errors="replace").strip()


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
        self._max_python_workers = parse_env_int("SANDBOX_MAX_PYTHON_WORKERS", 2, minimum=1)
        self._python_spares: dict[str, SandboxWorker] = {}
        self._python_running = 0
        python_memory_limit_mb = parse_env_int("SANDBOX_PYTHON_MEMORY_LIMIT_MB", 1024, minimum=64)
        if python_memory_limit_mb >= _WASM32_ADDRESS_SPACE_MB:
            raise ValueError(f"SANDBOX_PYTHON_MEMORY_LIMIT_MB must be below {_WASM32_ADDRESS_SPACE_MB}")
        self._python_memory_limit_bytes = python_memory_limit_mb * 1024 * 1024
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
            except Exception as exc:  # noqa: BLE001 - log one eviction failure and keep the maintenance loop alive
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
        for tenant_id in [
            tenant_id
            for tenant_id, spare in self._python_spares.items()
            if not spare.is_running() or now - spare.last_used > self._idle_ttl
        ]:
            self._python_spares.pop(tenant_id).discard()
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
        argv = build_deno_run_argv(bundle_dir=bundle_dir, network_allowlist=key.network_allowlist, daemon=True)
        worker = SandboxWorker(argv=argv, network_allowlist=key.network_allowlist, announces_ready=False)
        self._workers[key] = worker
        return worker

    def _spawn_python_worker(self) -> SandboxWorker:
        """Start a Python worker; it loads Pyodide in its own process and announces ready when warm."""
        argv = build_deno_python_argv(
            pyodide_dir=require_pyodide_dir(),
            memory_limit_bytes=self._python_memory_limit_bytes,
        )
        return SandboxWorker(argv=argv, network_allowlist=(), announces_ready=True)

    def _take_python_worker(self, tenant_id: str) -> SandboxWorker:
        """Return the tenant's warm spare, or a new worker when it has none; the caller holds ``_lock``."""
        self._evict_idle_workers()
        spare = self._python_spares.pop(tenant_id, None)
        if spare is not None:
            return spare
        if len(self._python_spares) + self._python_running >= self._max_python_workers:
            if not self._python_spares:
                raise RuntimeError("Python sandbox worker pool is at capacity")
            oldest = min(self._python_spares, key=lambda item: self._python_spares[item].last_used)
            self._python_spares.pop(oldest).discard()
        return self._spawn_python_worker()

    def _replenish_python_spare(self, tenant_id: str) -> None:
        """Warm one spare for ``tenant_id`` when the Python worker cap leaves room; the caller holds ``_lock``."""
        if self._shutting_down or tenant_id in self._python_spares:
            return
        if len(self._python_spares) + self._python_running >= self._max_python_workers:
            return
        self._python_spares[tenant_id] = self._spawn_python_worker()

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

    def run_python(
        self,
        *,
        tenant_id: str,
        params: dict[str, Any],
        timeout: float,
        startup_timeout: float,
    ) -> Any:
        """Run one Python analysis request on a single-use Pyodide worker for ``tenant_id``.

        The tenant's pre-warmed spare serves the request when one exists; otherwise a worker is started and gets
        ``startup_timeout`` to load before the request's own ``timeout`` starts. Either deadline kills the worker
        and raises ``SandboxWorkerTimeoutError``. The worker is discarded after the run, so every run gets a
        fresh interpreter, and a new spare is warmed for the tenant while the Python worker cap allows.
        """
        resolved_tenant_id = _require_tenant_id(tenant_id)
        with self._active_condition:
            if self._shutting_down:
                raise RuntimeError("Sandbox worker pool is shutting down")
            worker = self._take_python_worker(resolved_tenant_id)
            self._python_running += 1
        try:
            worker.ensure_ready(timeout=startup_timeout)
            return worker.run_python(params=params, timeout=timeout)
        finally:
            worker.discard()
            with self._active_condition:
                self._python_running -= 1
                self._replenish_python_spare(resolved_tenant_id)
                self._active_condition.notify_all()

    def shutdown(self) -> None:
        with self._active_condition:
            self._shutting_down = True
        self._stop_eviction.set()
        if self._eviction_thread.is_alive():
            self._eviction_thread.join(timeout=2.0)
        with self._active_condition:
            while self._active_workers or self._python_running:
                self._active_condition.wait(timeout=0.1)
            workers = list(self._workers.values())
            self._workers.clear()
            spares = list(self._python_spares.values())
            self._python_spares.clear()
            bundle_dirs = list(self._bundle_dirs.values())
            self._bundle_dirs.clear()
        for worker in workers:
            worker.close()
        for spare in spares:
            spare.discard()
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


__all__ = [
    "SandboxWorkerPool",
    "SandboxWorkerProtocolError",
    "SandboxWorkerTimeoutError",
    "get_sandbox_worker_pool",
    "shutdown_sandbox_worker_pool",
]
