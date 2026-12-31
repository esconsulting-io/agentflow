"""Single-use SugarBun workers for Python and JavaScript.

``execute_code`` / ``python_stats`` run model-written Python on Pyodide (CPython compiled to WebAssembly). Each
worker is a stateful SugarBun worker bound to the runner bundle (``sandbox/pyodide/runner.ts``): the stateful mode
keeps the interpreter loaded by the ``warm`` call alive for the one ``run`` call that follows, and the worker is
discarded after it. Customer JavaScript tools use the stateless pool in ``sugarbun_pool``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import threading
import time
from typing import Any

from agentflow_core.config.database_pool import parse_env_int
from agentflow_core.core_paths import SANDBOX_ROOT
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.tools.sandbox.pyodide_assets import require_pyodide_dir
from agentflow_core.tools.sandbox.python_runner import python_runner_bundle_path
from agentflow_core.tools.sandbox.sugarbun_sdk import import_sugarbun
from agentflow_core.utils.validation import trimmed_str_or_none

logger = get_logger()

_POOL_LOCK = threading.Lock()
_POOL: SandboxWorkerPool | None = None
_WASM32_ADDRESS_SPACE_MB = 4096
# SugarBun caps the whole worker process; the JavaScript heap and compiled code sit beside WebAssembly memory.
_PROCESS_MEMORY_HEADROOM_MB = 608
_MAX_RESULT_BYTES = 32 * 1024 * 1024
_MAX_STDERR_BYTES = 65536
# SugarBun kills the worker at the call deadline; this only bounds a supervisor that stops answering.
_SUPERVISOR_GRACE_SECONDS = 5.0


class SandboxWorkerTimeoutError(TimeoutError):
    """A sandbox worker call exceeded its deadline; the worker process was killed."""


class SandboxWorkerProtocolError(RuntimeError):
    """A sandbox worker answered the warm call with something other than its ready marker; it was killed."""


def _first_line(error: BaseException) -> str:
    message = str(error).strip()
    line = message.splitlines()[0] if message else "Sandbox worker request failed"
    return line.removeprefix("error: ")


def _refuse_host_call(name: str, _payload: Any) -> Any:
    """``sugarbun.hostCall`` is reachable from Python through ``js``; Python analysis has no host bridge."""
    raise PermissionError(f"Host calls are not available to sandboxed code: {name}")


class SandboxWorker:
    """One stateful SugarBun worker that loads Pyodide once and runs one request."""

    def __init__(
        self,
        *,
        process_memory_mb: int,
        bundle_path: str,
        pyodide_dir: str,
        memory_limit_bytes: int,
        startup_timeout: float,
    ) -> None:
        self._sugarbun = import_sugarbun()
        self._worker = self._sugarbun.Worker.spawn(
            memory_mb=process_memory_mb,
            cpu=1,
            max_stdout_bytes=_MAX_RESULT_BYTES,
            max_stderr_bytes=_MAX_STDERR_BYTES,
            max_body_mb=1,
            stateful=True,
        )
        self._warm_error: BaseException | None = None
        self._warmed = threading.Event()
        # The worker warms on its own thread so it can load Pyodide while it waits as a spare.
        threading.Thread(
            target=self._warm,
            args=(bundle_path, pyodide_dir, memory_limit_bytes, startup_timeout),
            name="sandbox-worker-warm",
            daemon=True,
        ).start()

    def _warm(self, bundle_path: str, pyodide_dir: str, memory_limit_bytes: int, startup_timeout: float) -> None:
        try:
            # The worker may read only the asset directory and gets no network, environment or CA grant.
            self._worker.load(
                bundle_path,
                toolkit=False,
                allow_net=[],
                allow_env=[],
                allow_read=[pyodide_dir],
                allow_private_net=False,
                ca_certs=[],
            )
            warmed = self._worker.call(
                None,
                {"op": "warm", "pyodide_dir": pyodide_dir, "memory_limit_bytes": memory_limit_bytes},
                timeout_s=startup_timeout,
                host_call=_refuse_host_call,
            ).value
            if warmed != {"ready": True}:
                raise SandboxWorkerProtocolError(f"Sandbox worker answered the warm call with {warmed!r}")
        except BaseException as exc:  # noqa: BLE001 - reported to the caller by ensure_ready
            self._warm_error = exc
            logger.debug("Sandbox worker warm-up failed", event="sandbox.worker_warm_failed", exc_info=True)
        finally:
            self._warmed.set()

    def discard(self) -> None:
        """Kill the worker immediately; used for single-use workers that hold no state worth draining."""
        self._worker.kill()

    def ready(self) -> bool:
        return self._warmed.is_set() and self._warm_error is None and self.is_running()

    def failed(self) -> bool:
        return not self.is_running() or (self._warmed.is_set() and self._warm_error is not None)

    def is_running(self) -> bool:
        return bool(self._worker.alive)

    def _timed_out(self, error: BaseException) -> bool:
        return isinstance(error, self._sugarbun.LimitError) and "wall-clock" in str(error)

    def ensure_ready(self, *, timeout: float) -> None:
        """Wait until the worker has loaded Pyodide; a worker that misses ``timeout`` or fails is killed."""
        if not self._warmed.wait(timeout):
            self.discard()
            raise SandboxWorkerTimeoutError(f"Sandbox worker did not become ready within {timeout} seconds")
        error = self._warm_error
        if error is None:
            return
        self.discard()
        if self._timed_out(error):
            raise SandboxWorkerTimeoutError(f"Sandbox worker did not become ready within {timeout} seconds") from None
        if isinstance(error, SandboxWorkerProtocolError):
            raise error
        raise RuntimeError(f"Sandbox worker failed to start: {_first_line(error)}") from error

    def run_python(self, *, params: dict[str, Any], timeout: float) -> Any:
        """Run one request; SugarBun kills the worker at ``timeout``, and a silent supervisor is killed here."""
        watchdog = threading.Timer(timeout + _SUPERVISOR_GRACE_SECONDS, self._worker.kill)
        watchdog.daemon = True
        watchdog.start()
        try:
            return self._worker.call(
                None, {"op": "run", **params}, timeout_s=timeout, host_call=_refuse_host_call
            ).value
        except self._sugarbun.SugarbunError as exc:
            if self._timed_out(exc) or watchdog.finished.is_set():
                self.discard()
                raise SandboxWorkerTimeoutError(f"Sandbox worker RPC timed out after {timeout} seconds") from None
            raise RuntimeError(_first_line(exc)) from None
        finally:
            watchdog.cancel()


def _container_memory_mib() -> int | None:
    """Sample container usage on Linux, including the child processes."""
    for path in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            return int(Path(path).read_text()) // (1024 * 1024)
        except (OSError, ValueError):
            continue
    return None


class SandboxWorkerPool:
    """Single-use Pyodide workers, with one pristine spare per process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_condition = threading.Condition(self._lock)
        self._shutting_down = False
        self._javascript_slots = threading.BoundedSemaphore(
            parse_env_int("SANDBOX_MAX_JAVASCRIPT_WORKERS", 2, minimum=1)
        )
        self._max_python_workers = parse_env_int("SANDBOX_MAX_PYTHON_WORKERS", 2, minimum=1)
        self._spare: SandboxWorker | None = None
        self._python_running = 0
        python_memory_limit_mb = parse_env_int("SANDBOX_PYTHON_MEMORY_LIMIT_MB", 1024, minimum=64)
        if python_memory_limit_mb >= _WASM32_ADDRESS_SPACE_MB:
            raise ValueError(f"SANDBOX_PYTHON_MEMORY_LIMIT_MB must be below {_WASM32_ADDRESS_SPACE_MB}")
        self._python_memory_limit_mb = python_memory_limit_mb
        self._python_startup_timeout = float(parse_env_int("SANDBOX_PYTHON_STARTUP_TIMEOUT_SECONDS", 60, minimum=1))
        self._startup_lock = threading.Lock()
        self._refill = threading.Event()
        self._maintainer: threading.Thread | None = None

    def prewarm(self) -> None:
        """Start one background producer. No tenant data enters the worker until exclusive checkout."""
        with self._active_condition:
            if self._shutting_down or self._maintainer is not None:
                return
            self._maintainer = threading.Thread(target=self._maintain_reserve, name="python-reserve", daemon=True)
            self._maintainer.start()
            self._refill.set()

    def _maintain_reserve(self) -> None:
        while True:
            self._refill.wait(60)
            self._refill.clear()
            try:
                with self._active_condition:
                    if self._shutting_down:
                        return
                    self._drop_failed_spare()
                    if self._spare is None and self._python_running == 0:
                        self._spare = self._spawn_python_worker()
                        self._active_condition.notify_all()
            except Exception as exc:  # noqa: BLE001 - retry on the next request or health check
                logger.warning(
                    "Python reserve unavailable",
                    event="sandbox.python.unavailable",
                    data=exception_log_data(exc),
                    exc_info=True,
                )

    def _drop_failed_spare(self) -> None:
        if self._spare is not None and self._spare.failed():
            self._spare.discard()
            self._spare = None

    def _spawn_python_worker(self) -> SandboxWorker:
        """Start a Python worker; it loads Pyodide in its own process while it waits to be used."""
        pyodide_dir = require_pyodide_dir()
        return SandboxWorker(
            process_memory_mb=self._python_memory_limit_mb + _PROCESS_MEMORY_HEADROOM_MB,
            bundle_path=python_runner_bundle_path(pyodide_dir),
            pyodide_dir=pyodide_dir,
            memory_limit_bytes=self._python_memory_limit_mb * 1024 * 1024,
            startup_timeout=self._python_startup_timeout,
        )

    def run_javascript(self, *, tenant_id: str, params: dict[str, Any], timeout: float) -> Any:
        """Run the fixed JS entry point without toolkit modules, grants or reusable process state."""
        _require_tenant_id(tenant_id)
        if not self._javascript_slots.acquire(timeout=timeout):
            raise SandboxWorkerTimeoutError("No JavaScript worker available")
        try:
            if self._shutting_down:
                raise RuntimeError("Sandbox worker pool is shutting down")
            sugarbun = import_sugarbun()
            bundle = sugarbun.bundle(SANDBOX_ROOT / "javascript" / "runner.ts")
            worker = sugarbun.Worker.spawn(
                memory_mb=256,
                cpu=1,
                max_stdout_bytes=_MAX_RESULT_BYTES,
                max_stderr_bytes=_MAX_STDERR_BYTES,
                max_body_mb=1,
            )
            watchdog = threading.Timer(timeout + _SUPERVISOR_GRACE_SECONDS, worker.kill)
            watchdog.daemon = True
            watchdog.start()
            try:
                worker.load(
                    bundle,
                    toolkit=False,
                    allow_net=[],
                    allow_env=[],
                    allow_read=[],
                    allow_private_net=False,
                    ca_certs=[],
                )
                return worker.call(None, params, timeout_s=timeout, host_call=_refuse_host_call).value
            except sugarbun.SugarbunError as exc:
                if "wall-clock" in str(exc) or watchdog.finished.is_set():
                    raise SandboxWorkerTimeoutError(f"JavaScript exceeded {timeout} seconds") from None
                raise RuntimeError(_first_line(exc)) from None
            finally:
                watchdog.cancel()
                worker.kill()
        finally:
            self._javascript_slots.release()

    def run_python(
        self,
        *,
        tenant_id: str,
        params: dict[str, Any],
        timeout: float,
        startup_timeout: float,
    ) -> Any:
        """Claim a pristine interpreter exactly once. Startup has its own deadline."""
        _require_tenant_id(tenant_id)
        start = time.monotonic()
        self.prewarm()
        with self._active_condition:
            if self._shutting_down:
                raise RuntimeError("Sandbox worker pool is shutting down")
            if self._python_running >= self._max_python_workers:
                raise RuntimeError("Python sandbox worker pool is at capacity")
            # Count callers waiting for startup against the cap. The producer only refills when idle.
            self._python_running += 1
            active = self._python_running
        worker = None
        ready = False
        running = None
        status = "startup_error"
        try:
            deadline = start + startup_timeout
            if not self._startup_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise SandboxWorkerTimeoutError("Timed out waiting for Python sandbox initialization")
            try:
                # Adopt any in-flight prewarm. Only the lock owner can start another interpreter.
                with self._active_condition:
                    self._drop_failed_spare()
                    worker = self._spare
                    self._spare = None
                if worker is None:
                    worker = self._spawn_python_worker()
                else:
                    ready = worker.ready()
                worker.ensure_ready(timeout=max(0.0, deadline - time.monotonic()))
            finally:
                self._startup_lock.release()
            running = time.monotonic()
            status = "execution_error"
            result = worker.run_python(params=params, timeout=timeout)
            status = "success" if isinstance(result, dict) and result.get("status") == "success" else "error"
            return result
        finally:
            end = time.monotonic()
            memory = _container_memory_mib()
            try:
                if worker is not None:
                    worker.discard()
            finally:
                with self._active_condition:
                    self._python_running -= 1
                    if self._python_running == 0:
                        self._refill.set()
                    self._active_condition.notify_all()
            logger.info(
                "Python sandbox execution",
                event="sandbox.python.run",
                data={
                    "ready": ready,
                    "wait_ms": round(((running if running is not None else end) - start) * 1000),
                    "run_ms": round((end - running) * 1000) if running is not None else None,
                    "active": active,
                    "memory_mib": memory,
                    "status": status,
                },
            )

    def shutdown(self) -> None:
        with self._active_condition:
            self._shutting_down = True
            self._refill.set()
            while self._python_running:
                self._active_condition.wait()
            spare = self._spare
            self._spare = None
        if self._maintainer is not None:
            self._maintainer.join()
        if spare is not None:
            spare.discard()


def _require_tenant_id(tenant_id: str | None) -> str:
    trimmed = trimmed_str_or_none(tenant_id)
    if trimmed is None:
        raise ValueError("tenant_id is required for sandbox worker pool invocation")
    return trimmed


def get_sandbox_worker_pool() -> SandboxWorkerPool:
    # allow[ASYNC-3/module-global-state:process-singleton]: created under _POOL_LOCK; reset=shutdown_sandbox_worker_pool
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = SandboxWorkerPool()
        return _POOL


async def shutdown_sandbox_worker_pool() -> None:
    # allow[ASYNC-3/module-global-state:process-singleton]: the reset hook itself; reset=shutdown_sandbox_worker_pool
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
