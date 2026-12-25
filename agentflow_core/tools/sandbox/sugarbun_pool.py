"""Run customer toolkit exports on warm SugarBun workers.

SugarBun has no notion of tenants: a worker is bound to one bundle and runs every
call in a fresh JavaScript context with that call's grants. This module owns the
pooling AgentFlow needs on top of that primitive: workers are keyed by tenant and
bundle hash, capped in total and per key, reaped after an idle TTL, and callers
queue for a free worker until their own deadline.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
import hashlib
import time
from typing import Any

from agentflow_core.config.database_pool import parse_env_int
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.sandbox.sugarbun_sdk import (
    agentflow_sandbox_virtual_modules,
    import_sugarbun,
    toolkit_bundle_source,
)
from agentflow_core.utils.async_tasks import every
from agentflow_core.utils.loop_local import LoopLocal

logger = get_logger()

HostCallHandler = Callable[[str, Any], Awaitable[Any]]

_BUNDLE_CACHE_MAX_ENTRIES = 128
_SHUTDOWN_CLOSE_TIMEOUT_SECONDS = 5.0
# Guest console output is diagnostics AgentFlow drops; SugarBun keeps at most this much of it per call.
_MAX_STDERR_BYTES = 65536


class SugarbunToolTimeout(Exception):
    """The call (including any wait for a free worker) passed its deadline."""


class SugarbunToolError(Exception):
    """The tool failed. The message is the guest error's first line, without a stack."""


class SugarbunToolLimitError(SugarbunToolError):
    """The call hit a SugarBun memory or output cap. The pool retires the worker that ran it."""


@dataclass(frozen=True)
class SugarbunPoolKey:
    tenant_id: str
    bundle_hash: str


@dataclass(frozen=True)
class SugarbunPoolLimits:
    max_workers: int
    max_workers_per_key: int
    idle_ttl_seconds: float
    evict_interval_seconds: float
    memory_mb: int
    max_body_mb: int
    max_result_bytes: int

    @classmethod
    def from_env(cls) -> SugarbunPoolLimits:
        return cls(
            max_workers=parse_env_int("SANDBOX_MAX_WORKERS", 20, minimum=1),
            max_workers_per_key=parse_env_int("SANDBOX_MAX_WORKERS_PER_TOOLKIT", 4, minimum=1),
            idle_ttl_seconds=float(parse_env_int("SANDBOX_WORKER_IDLE_TTL_SECONDS", 300, minimum=1)),
            evict_interval_seconds=float(parse_env_int("SANDBOX_WORKER_EVICT_INTERVAL_SECONDS", 60, minimum=1)),
            memory_mb=parse_env_int("SANDBOX_WORKER_MEMORY_MB", 128, minimum=16),
            max_body_mb=parse_env_int("SANDBOX_MAX_BODY_MB", 1, minimum=1),
            max_result_bytes=parse_env_int("SANDBOX_MAX_RESULT_BYTES", 1024 * 1024, minimum=16),
        )


@dataclass
class _PooledWorker:
    key: SugarbunPoolKey
    worker: Any
    last_used: float = field(default_factory=time.monotonic)

    @property
    def alive(self) -> bool:
        return bool(self.worker.alive)


class SugarbunBundleCache:
    """Bundle each distinct module source once per process. Bundles are deterministic, so a hash is a cache key."""

    def __init__(self, max_entries: int = _BUNDLE_CACHE_MAX_ENTRIES) -> None:
        self._entries: OrderedDict[str, Any] = OrderedDict()
        self._max_entries = max_entries
        self._locks: dict[str, asyncio.Lock] = {}

    async def bundle(self, source: str, *, name: str) -> Any:
        sugarbun = import_sugarbun()
        modules = agentflow_sandbox_virtual_modules()
        sdk_digest = hashlib.sha256(
            "\0".join(f"{name}\0{text}" for name, text in sorted(modules.items())).encode("utf-8")
        ).hexdigest()
        source_digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        cache_key = f"{name}:{source_digest}:{sdk_digest}"
        cached = self._entries.get(cache_key)
        if cached is not None:
            self._entries.move_to_end(cache_key)
            return cached
        lock = self._locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            try:
                cached = self._entries.get(cache_key)
                if cached is None:
                    cached = await sugarbun.bundle_source_async(
                        toolkit_bundle_source(source), name=name, toolkit=True, modules=modules
                    )
                    self._entries[cache_key] = cached
                    while len(self._entries) > self._max_entries:
                        self._entries.popitem(last=False)
            finally:
                # The first holder removes the lock whether bundling succeeded, failed or was cancelled; a queued
                # caller never removes a newer lock created after that.
                if self._locks.get(cache_key) is lock:
                    del self._locks[cache_key]
        return cached


class SugarbunWorkerPool:
    """Warm SugarBun workers for one event loop."""

    def __init__(
        self,
        limits: SugarbunPoolLimits | None = None,
        *,
        spawn_worker: Callable[[SugarbunPoolLimits], Coroutine[Any, Any, Any]] | None = None,
    ) -> None:
        self.limits = limits or SugarbunPoolLimits.from_env()
        self._spawn_worker = spawn_worker or _spawn_sugarbun_worker
        self._idle: dict[SugarbunPoolKey, list[_PooledWorker]] = {}
        self._busy: set[Any] = set()
        self._counts: dict[SugarbunPoolKey, int] = {}
        self._total = 0
        self._condition = asyncio.Condition()
        self._shutting_down = False
        self._sweeper: asyncio.Task[None] | None = None

    @property
    def worker_count(self) -> int:
        return self._total

    async def invoke(
        self,
        *,
        tenant_id: str,
        bundle: Any,
        export_name: str,
        args: dict[str, Any],
        time_limit: float,
        host_call: HostCallHandler | None,
    ) -> Any:
        """Call one export. Raises ``SugarbunToolTimeout`` or ``SugarbunToolError``; nothing else is expected."""
        if not isinstance(tenant_id, str) or not tenant_id:
            raise ValueError("tenant_id is required for sandbox worker pool invocation")
        deadline = time.monotonic() + time_limit
        key = SugarbunPoolKey(tenant_id=tenant_id, bundle_hash=bundle.hash)
        pooled = await self._acquire(key, bundle, deadline)
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SugarbunToolTimeout()
            return await _call_worker(
                pooled.worker,
                export_name=export_name,
                args=args,
                time_limit=remaining,
                host_call=host_call,
            )
        except SugarbunToolLimitError:
            # A worker that hit a cap does not serve another call, even where SugarBun kept its process.
            await _kill_worker(pooled.worker)
            raise
        finally:
            await self._release(pooled)

    async def _acquire(self, key: SugarbunPoolKey, bundle: Any, deadline: float) -> _PooledWorker:
        self._ensure_sweeper()
        async with self._condition:
            while True:
                if self._shutting_down:
                    raise SugarbunToolError("Sandbox worker pool is shutting down")
                idle = self._idle.get(key)
                while idle:
                    pooled = idle.pop()
                    if pooled.alive:
                        self._busy.add(pooled.worker)
                        return pooled
                    self._forget(pooled)
                if self._counts.get(key, 0) < self.limits.max_workers_per_key and (
                    self._total < self.limits.max_workers or self._evict_oldest_idle()
                ):
                    self._counts[key] = self._counts.get(key, 0) + 1
                    self._total += 1
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SugarbunToolTimeout()
                try:
                    await asyncio.wait_for(self._condition.wait(), timeout=remaining)
                except TimeoutError:
                    raise SugarbunToolTimeout() from None

        worker = None
        try:
            worker = await self._start_worker_by(deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SugarbunToolTimeout()
            try:
                # Cancelling a load kills the worker, so the deadline never leaves a half-loaded worker running.
                await asyncio.wait_for(worker.load(bundle), timeout=remaining)
            except TimeoutError:
                raise SugarbunToolTimeout() from None
        except BaseException:
            if worker is not None:
                _close_in_background(worker)
            async with self._condition:
                self._release_slot(key)
                self._condition.notify_all()
            raise
        async with self._condition:
            if self._shutting_down:
                self._release_slot(key)
                self._condition.notify_all()
                _close_in_background(worker)
                raise SugarbunToolError("Sandbox worker pool is shutting down")
            self._busy.add(worker)
        return _PooledWorker(key=key, worker=worker)

    async def _start_worker_by(self, deadline: float) -> Any:
        """Spawn a worker within ``deadline``; a spawn that finishes after it is closed rather than leaked."""
        spawn = asyncio.get_running_loop().create_task(self._spawn_worker(self.limits))
        done, _ = await asyncio.wait({spawn}, timeout=max(0.0, deadline - time.monotonic()))
        if spawn in done:
            return spawn.result()
        spawn.add_done_callback(_close_spawned_late)
        raise SugarbunToolTimeout()

    async def _release(self, pooled: _PooledWorker) -> None:
        async with self._condition:
            self._busy.discard(pooled.worker)
            if pooled.alive and not self._shutting_down:
                pooled.last_used = time.monotonic()
                self._idle.setdefault(pooled.key, []).append(pooled)
            else:
                self._forget(pooled)
            self._condition.notify_all()

    def _forget(self, pooled: _PooledWorker) -> None:
        self._release_slot(pooled.key)
        _close_in_background(pooled.worker)

    def _release_slot(self, key: SugarbunPoolKey) -> None:
        count = self._counts.get(key, 0) - 1
        if count > 0:
            self._counts[key] = count
        else:
            self._counts.pop(key, None)
        self._total -= 1

    def _evict_oldest_idle(self) -> bool:
        candidates = [pooled for workers in self._idle.values() for pooled in workers]
        if not candidates:
            return False
        oldest = min(candidates, key=lambda pooled: pooled.last_used)
        self._idle[oldest.key].remove(oldest)
        self._forget(oldest)
        return True

    async def evict_idle_workers(self) -> int:
        now = time.monotonic()
        async with self._condition:
            expired = [
                pooled
                for workers in self._idle.values()
                for pooled in workers
                if now - pooled.last_used > self.limits.idle_ttl_seconds or not pooled.alive
            ]
            for pooled in expired:
                self._idle[pooled.key].remove(pooled)
                self._forget(pooled)
            self._idle = {key: workers for key, workers in self._idle.items() if workers}
            if expired:
                self._condition.notify_all()
        if expired:
            logger.info(
                f"Evicted {len(expired)} idle SugarBun sandbox worker(s)",
                event="sandbox_worker_idle_eviction",
                data={"evicted": len(expired), "remaining": self._total},
            )
        return len(expired)

    def _ensure_sweeper(self) -> None:
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.get_running_loop().create_task(self._sweep_forever())

    async def _sweep_forever(self) -> None:
        async for _tick in every(self.limits.evict_interval_seconds):
            try:
                await self.evict_idle_workers()
            except Exception:  # noqa: BLE001 - the sweeper must outlive one failed sweep
                logger.warning(
                    "SugarBun sandbox worker idle eviction sweep failed",
                    event="sandbox.sugarbun.eviction_failed",
                    exc_info=True,
                )

    async def shutdown(self) -> None:
        """Close idle workers and kill workers still in a call; their callers get ``SugarbunToolError``."""
        async with self._condition:
            self._shutting_down = True
            idle = [pooled for workers in self._idle.values() for pooled in workers]
            busy = list(self._busy)
            self._idle.clear()
            for pooled in idle:
                self._release_slot(pooled.key)
            self._condition.notify_all()
        if self._sweeper is not None:
            self._sweeper.cancel()
        # allow[ASYNC-3/unbounded-gather:capped-upstream]: idle and busy together hold at most SANDBOX_MAX_WORKERS
        await asyncio.gather(
            *(_close_worker(pooled.worker) for pooled in idle),
            *(_kill_worker(worker) for worker in busy),
            return_exceptions=True,
        )


async def _spawn_sugarbun_worker(limits: SugarbunPoolLimits) -> Any:
    sugarbun = import_sugarbun()
    return await sugarbun.AsyncWorker.spawn(
        memory_mb=limits.memory_mb,
        cpu=1,
        max_body_mb=limits.max_body_mb,
        max_stdout_bytes=limits.max_result_bytes,
        max_stderr_bytes=_MAX_STDERR_BYTES,
    )


async def _call_worker(
    worker: Any,
    *,
    export_name: str,
    args: dict[str, Any],
    time_limit: float,
    host_call: HostCallHandler | None,
) -> Any:
    sugarbun = import_sugarbun()
    try:
        # Every grant is explicit on every call, and every one is empty: network, environment, files and CAs.
        # A tool's HTTP goes through the host (``http.request``), which applies its declared hosts, resolves
        # public addresses only and enforces the eval egress guard; SugarBun itself opens no connection.
        result = await worker.call(
            export_name,
            args,
            allow_net=[],
            allow_private_net=False,
            allow_private_hosts=[],
            allow_env=[],
            allow_read=[],
            ca_certs=[],
            timeout_s=time_limit,
            host_call=host_call,
        )
    except sugarbun.LimitError as exc:
        if "wall-clock" in str(exc):
            raise SugarbunToolTimeout() from exc
        raise SugarbunToolLimitError(_first_line(str(exc))) from exc
    except sugarbun.SugarbunError as exc:
        raise SugarbunToolError(_first_line(str(exc))) from exc
    return result.value


def _first_line(message: str) -> str:
    line = message.strip().splitlines()[0] if message.strip() else "Sandbox worker request failed"
    return line.removeprefix("error: ")


def _close_in_background(worker: Any) -> None:
    task = asyncio.get_running_loop().create_task(_close_worker(worker))
    closing = _CLOSING.get()
    closing.add(task)
    task.add_done_callback(closing.discard)


async def _close_worker(worker: Any) -> None:
    try:
        await asyncio.wait_for(worker.close(), timeout=_SHUTDOWN_CLOSE_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - closing a dead worker must not fail the caller
        logger.debug(
            "SugarBun worker close failed",
            event="sandbox.sugarbun.close_failed",
            data={"error_type": type(exc).__name__, "error": redact_text(str(exc), max_chars=500)},
            exc_info=True,
        )


def _close_spawned_late(spawn: asyncio.Task[Any]) -> None:
    if spawn.cancelled() or spawn.exception() is not None:
        return
    _close_in_background(spawn.result())


async def _kill_worker(worker: Any) -> None:
    try:
        await asyncio.wait_for(worker.kill(), timeout=_SHUTDOWN_CLOSE_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - killing an exited worker must not fail the caller
        logger.warning("SugarBun worker kill failed", event="sandbox.sugarbun.kill_failed", exc_info=True)


# Workers and their tasks belong to one event loop, so each loop gets its own pool and its own closing-task set.
_CLOSING: LoopLocal[set[asyncio.Task[None]]] = LoopLocal(set)
_POOLS: LoopLocal[SugarbunWorkerPool] = LoopLocal(SugarbunWorkerPool)
_BUNDLES = SugarbunBundleCache()


def get_sugarbun_worker_pool() -> SugarbunWorkerPool:
    return _POOLS.get()


def get_sugarbun_bundle_cache() -> SugarbunBundleCache:
    return _BUNDLES


async def shutdown_sugarbun_worker_pool() -> None:
    pool = _POOLS.pop()
    if pool is not None:
        await pool.shutdown()


__all__ = [
    "SugarbunBundleCache",
    "SugarbunPoolKey",
    "SugarbunPoolLimits",
    "SugarbunToolError",
    "SugarbunToolLimitError",
    "SugarbunToolTimeout",
    "SugarbunWorkerPool",
    "get_sugarbun_bundle_cache",
    "get_sugarbun_worker_pool",
    "shutdown_sugarbun_worker_pool",
]
