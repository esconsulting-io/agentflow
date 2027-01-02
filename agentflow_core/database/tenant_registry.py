"""Managed process-local lifecycle for tenant PostgreSQL engines and sessions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Protocol

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from agentflow_core.config.tenant_database import TenantDatabaseRegistrySettings, pool_capacity
from agentflow_core.database.admission_retry import acquire_with_retry, retrying_admission_active
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.database.lease_accounting import lease_ended, lease_started
from agentflow_core.database.nested_leases import enter_lease, exit_lease
from agentflow_core.database.schema_readiness import require_tenant_schema
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_gauge, safe_histogram, safe_increment
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.async_tasks import await_cancellation_safe, every

logger = get_logger()


SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class TenantDatabase(Protocol):
    """Database surface owned by the tenant registry."""

    @property
    def engine(self) -> AsyncEngine | None: ...

    @property
    def async_session_factory(self) -> SessionFactory: ...

    async def initialize(self) -> None: ...

    async def close(self) -> None: ...

    @async_session_factory.setter
    def async_session_factory(self, factory: SessionFactory) -> None: ...


def _assert_admission_limit_fits_pool_capacity(limit: int) -> None:
    """Hold the per-tenant admission limit to pool capacity.

    The limit must never exceed ``DB_POOL_SIZE + DB_MAX_OVERFLOW``: admission
    beyond pool capacity reintroduces QueuePool waits up to ``DB_POOL_TIMEOUT``
    — the silent 30s stall the fast retryable 503 exists to prevent. Defaults
    (11 <= 1 + 10) satisfy the invariant; a config that breaks it fails loudly
    instead of degrading latency quietly.

    Checked when the registry is constructed *and enabled*, not at import: a
    stale ``DB_TENANT_ADMISSION_LIMIT`` left behind by an operator turning the
    managed registry off must not brick the ``DB_TENANT_REGISTRY_ENABLED=false``
    rollback, which never opens a managed lease and so cannot hit the stall.
    """
    capacity = pool_capacity()
    if limit > capacity:
        raise ValueError(
            "DB_TENANT_ADMISSION_LIMIT exceeds pool capacity "
            f"DB_POOL_SIZE + DB_MAX_OVERFLOW ({capacity}); admission past pool capacity "
            "queues on the pool for up to DB_POOL_TIMEOUT instead of failing fast"
        )


def background_admission_limit(tenant_admission_limit: int) -> int:
    """Sessions that work retrying admission may hold at once in one tenant; a third of the limit stays free for
    interactive requests."""
    return max(1, tenant_admission_limit - -(-tenant_admission_limit // 3))


class _AdmissionGate:
    def __init__(self, limit: int, scope: str):
        self._semaphore = asyncio.Semaphore(limit)
        self.scope = scope
        self.active = 0
        self.waiting = 0

    async def acquire(self, timeout_seconds: float) -> float:
        started = time.monotonic()
        self.waiting += 1
        self._emit_counts()
        try:
            async with asyncio.timeout(timeout_seconds):
                await self._semaphore.acquire()
        except TimeoutError as exc:
            safe_increment("database.admission.saturated", tags=[f"scope:{self.scope}"], include_tenant=False)
            raise DatabaseBusyError(scope=self.scope, retry_after_seconds=1) from exc
        finally:
            self.waiting -= 1
            self._emit_counts()
        self.active += 1
        self._emit_counts()
        waited = time.monotonic() - started
        safe_histogram(
            "database.admission.wait_seconds",
            waited,
            tags=[f"scope:{self.scope}"],
            include_tenant=False,
        )
        return waited

    def release(self) -> None:
        self.active -= 1
        self._semaphore.release()
        self._emit_counts()

    def _emit_counts(self) -> None:
        safe_gauge("database.admission.active", self.active, tags=[f"scope:{self.scope}"], include_tenant=False)
        safe_gauge("database.admission.waiting", self.waiting, tags=[f"scope:{self.scope}"], include_tenant=False)


@dataclass(slots=True)
class _TenantEntry:
    tenant_name: str
    database: TenantDatabase
    raw_session_factory: SessionFactory
    tenant_gate: _AdmissionGate
    background_gate: _AdmissionGate
    last_used_at: float
    reserved_until: float
    pending_leases: int = 0
    active_leases: int = 0
    disposed: bool = False
    closed_by_shutdown: bool = False
    report_checked_out: bool = False
    _checkout_lock: threading.Lock = field(default_factory=threading.Lock)
    _checked_out: int = 0

    @property
    def checked_out(self) -> int:
        with self._checkout_lock:
            return self._checked_out

    def on_checkout(self, dbapi_connection, connection_record, connection_proxy) -> None:  # noqa: ARG002
        with self._checkout_lock:
            self._checked_out += 1
            checked_out = self._checked_out
        if self.report_checked_out:
            safe_gauge("database.pool.checked_out", checked_out, include_tenant=False)

    def on_checkin(self, dbapi_connection, connection_record) -> None:  # noqa: ARG002
        with self._checkout_lock:
            self._checked_out = max(0, self._checked_out - 1)
            checked_out = self._checked_out
        if self.report_checked_out:
            safe_gauge("database.pool.checked_out", checked_out, include_tenant=False)


class _ManagedSessionFactory:
    def __init__(self, registry: TenantDatabaseRegistry, entry: _TenantEntry):
        self._registry = registry
        self._entry = entry

    def __call__(self) -> AbstractAsyncContextManager[AsyncSession]:
        return self._registry.session(self._entry)

    @property
    def admission_enabled(self) -> bool:
        return self._registry.settings.enabled


def sessions_are_admission_leases(database: object) -> bool:
    """True when ``database`` admits every session through the managed registry.

    With ``DB_TENANT_REGISTRY_ENABLED=true`` a session waits for admission for
    at most ``DB_ADMISSION_TIMEOUT_SECONDS`` and then fails with
    ``DatabaseBusyError``, so the time a caller holds one session is what other
    waiters on the same tenant have to outlast. With the registry disabled
    sessions come straight from the pool and no such wait exists.
    """
    factory = getattr(database, "async_session_factory", None)
    return isinstance(factory, _ManagedSessionFactory) and factory.admission_enabled


class TenantDatabaseRegistry:
    """Own one engine per active tenant and one managed lease per session context."""

    def __init__(
        self,
        *,
        create_database: Callable[[str], TenantDatabase],
        max_instances: int,
        settings: TenantDatabaseRegistrySettings,
    ):
        if settings.enabled:
            _assert_admission_limit_fits_pool_capacity(settings.tenant_admission_limit)
        self._create_database = create_database
        self.max_instances = max_instances
        self.settings = settings
        self.instances: dict[str, TenantDatabase] = {}
        self._entries: dict[str, _TenantEntry] = {}
        self._creation_locks: dict[str, asyncio.Lock] = {}
        self._creation_lock_users: dict[str, int] = {}
        self._creating: set[str] = set()
        self._creation_tasks: set[asyncio.Task[object]] = set()
        self._lock = asyncio.Lock()
        self._capacity_changed = asyncio.Condition(self._lock)
        self._process_gate = _AdmissionGate(settings.process_admission_limit, "process")
        self._draining = False
        self._reaper_task: asyncio.Task[None] | None = None

    async def get_or_create(self, tenant_name: str) -> TenantDatabase:
        async with self._lock:
            entry = self._entries.get(tenant_name)
            if entry is not None:
                entry.last_used_at = time.monotonic()
                return entry.database
            if self._draining:
                raise RuntimeError("Tenant database registry is shutting down")
            lock = self._creation_locks.setdefault(tenant_name, asyncio.Lock())
            self._creation_lock_users[tenant_name] = self._creation_lock_users.get(tenant_name, 0) + 1
            creation_task = asyncio.current_task()
            if creation_task is not None:
                self._creation_tasks.add(creation_task)

        try:
            async with lock:
                return await self._create_under_tenant_lock(tenant_name)
        finally:
            async with self._lock:
                remaining_users = self._creation_lock_users[tenant_name] - 1
                if remaining_users == 0:
                    self._creation_lock_users.pop(tenant_name, None)
                    if self._creation_locks.get(tenant_name) is lock:
                        self._creation_locks.pop(tenant_name, None)
                else:
                    self._creation_lock_users[tenant_name] = remaining_users
                if creation_task is not None:
                    self._creation_tasks.discard(creation_task)

    async def _create_under_tenant_lock(self, tenant_name: str) -> TenantDatabase:
        async with self._lock:
            entry = self._entries.get(tenant_name)
            if entry is not None:
                entry.last_used_at = time.monotonic()
                return entry.database
            if self._draining:
                raise RuntimeError("Tenant database registry is shutting down")
            evicted = await self._reserve_creation_locked(tenant_name)

        database: TenantDatabase | None = None
        published_entry: _TenantEntry | None = None
        try:
            await await_cancellation_safe(self._dispose_entries(evicted, reason="capacity"))
            database = self._create_database(tenant_name)
            await database.initialize()
            await require_tenant_schema(database)
            entry = self._build_entry(tenant_name, database)
            async with self._lock:
                if self._draining:
                    raise RuntimeError("Tenant database registry is shutting down")
                self._creating.discard(tenant_name)
                self._start_reaper_locked()
                self._entries[tenant_name] = entry
                self.instances[tenant_name] = database
                published_entry = entry
            logger.debug(
                f"Tenant database initialized: {tenant_name}",
                event="database.registry.tenant_initialized",
                data={"managed_registry_enabled": self.settings.enabled},
            )
            return database
        except BaseException:
            async with self._lock:
                if published_entry is not None and self._entries.get(tenant_name) is published_entry:
                    self._remove_entry_locked(published_entry)
                self._creating.discard(tenant_name)
                self._capacity_changed.notify_all()
            if database is not None:
                with contextlib.suppress(Exception):
                    await database.close()
            raise

    async def _reserve_creation_locked(self, tenant_name: str) -> list[_TenantEntry]:
        """Reserve one instance slot for ``tenant_name`` while holding ``self._lock``.

        A full cache without eviction can never free a slot, so it fails at once. With
        eviction, the least recently used idle entry is evicted; when every slot is held by a
        leased entry or an in-flight initialization, the caller waits for one to become free for
        up to ``admission_timeout_seconds`` and then fails with a retryable ``DatabaseBusyError``.
        A newly initialized entry stays reserved for its creator until its first session lease
        or for one admission window, so concurrent waiters cannot evict it before it is used.
        """
        deadline = time.monotonic() + self.settings.admission_timeout_seconds
        while True:
            if self._draining:
                raise RuntimeError("Tenant database registry is shutting down")
            if len(self._entries) + len(self._creating) < self.max_instances:
                self._creating.add(tenant_name)
                return []
            if not (self.settings.enabled and self.settings.idle_eviction_enabled):
                raise RuntimeError("Tenant database instance cache is at capacity")
            now = time.monotonic()
            victim = min(
                (entry for entry in self._entries.values() if self._can_evict(entry)),
                key=lambda item: (max(now, item.reserved_until), item.last_used_at),
                default=None,
            )
            if victim is not None and victim.reserved_until <= now:
                self._remove_entry_locked(victim)
                self._creating.add(tenant_name)
                return [victim]
            # Reservations expire without a lease release, so no notification wakes the queue.
            wake_at = min(deadline, victim.reserved_until) if victim is not None else deadline
            try:
                async with asyncio.timeout(max(0.0, wake_at - time.monotonic())):
                    await self._capacity_changed.wait()
            except TimeoutError as exc:
                if wake_at < deadline:
                    continue
                safe_increment("database.admission.saturated", tags=["scope:instance"], include_tenant=False)
                raise DatabaseBusyError(
                    scope="instance",
                    retry_after_seconds=self.settings.retry_after_seconds,
                ) from exc

    def _build_entry(self, tenant_name: str, database: TenantDatabase) -> _TenantEntry:
        raw_session_factory = database.async_session_factory
        entry = _TenantEntry(
            tenant_name=tenant_name,
            database=database,
            raw_session_factory=raw_session_factory,
            tenant_gate=_AdmissionGate(self.settings.tenant_admission_limit, "tenant"),
            background_gate=_AdmissionGate(
                background_admission_limit(self.settings.tenant_admission_limit), "tenant_background"
            ),
            last_used_at=time.monotonic(),
            reserved_until=time.monotonic() + self.settings.admission_timeout_seconds,
            report_checked_out=self.settings.enabled,
        )
        database.async_session_factory = _ManagedSessionFactory(self, entry)
        engine = database.engine
        if engine is not None and hasattr(engine, "sync_engine"):
            event.listen(engine.sync_engine.pool, "checkout", entry.on_checkout)
            event.listen(engine.sync_engine.pool, "checkin", entry.on_checkin)
        return entry

    @contextlib.asynccontextmanager
    async def session(self, entry: _TenantEntry) -> AsyncIterator[AsyncSession]:
        # QRY-2: report a second lease on this tenant by the same task before it can wait on itself.
        lease = enter_lease(entry.tenant_name)
        accounted = lease_started(lease.origin)
        try:
            async with AsyncExitStack() as stack:
                # Work that retries admission is background work. A nested lease already holds a background slot.
                background = retrying_admission_active() and not lease.nested
                session = await acquire_with_retry(
                    lambda: stack.enter_async_context(self._admitted_session(entry, background=background)),
                    nested=lease.nested,
                )
                yield session
        finally:
            lease_ended(accounted)
            exit_lease(lease)

    @contextlib.asynccontextmanager
    async def _admitted_session(self, entry: _TenantEntry, *, background: bool) -> AsyncIterator[AsyncSession]:
        while True:
            async with self._lock:
                if entry.closed_by_shutdown:
                    raise RuntimeError("Tenant database registry is shutting down")
                current_entry = self._entries.get(entry.tenant_name)
                if current_entry is entry:
                    if self._draining or entry.disposed:
                        raise RuntimeError("Tenant database registry is shutting down")
                    entry.pending_leases += 1
                    entry.last_used_at = time.monotonic()
                    entry.reserved_until = 0.0
                    break
                if current_entry is not None:
                    entry = current_entry
                    continue
            await self.get_or_create(entry.tenant_name)

        process_acquired = False
        tenant_acquired = False
        background_acquired = False
        pending_lease_registered = True
        lease_registered = False
        lease_started: float | None = None
        started = time.monotonic()
        deadline = started + self.settings.admission_timeout_seconds
        try:
            if self.settings.enabled:
                # A hot tenant's queued borrowers must not consume process-wide permits.
                try:
                    if background:
                        await entry.background_gate.acquire(self.settings.admission_timeout_seconds)
                        background_acquired = True
                    await entry.tenant_gate.acquire(max(0.001, deadline - time.monotonic()))
                except DatabaseBusyError as exc:
                    raise DatabaseBusyError(
                        scope=exc.scope,
                        retry_after_seconds=self.settings.retry_after_seconds,
                    ) from exc
                tenant_acquired = True
                remaining = max(0.001, deadline - time.monotonic())
                await self._process_gate.acquire(remaining)
                process_acquired = True
            async with self._lock:
                entry.pending_leases -= 1
                pending_lease_registered = False
                if self._draining or entry.disposed:
                    raise RuntimeError("Tenant database registry is shutting down")
                entry.active_leases += 1
                entry.last_used_at = time.monotonic()
                lease_registered = True
                lease_started = time.monotonic()
            async with entry.raw_session_factory() as session:
                yield session
        except DatabaseBusyError as exc:
            if exc.retry_after_seconds != self.settings.retry_after_seconds:
                raise DatabaseBusyError(
                    scope=exc.scope,
                    retry_after_seconds=self.settings.retry_after_seconds,
                ) from exc
            raise
        finally:
            if pending_lease_registered:
                async with self._lock:
                    entry.pending_leases -= 1
                    entry.last_used_at = time.monotonic()
                    self._capacity_changed.notify_all()
            if lease_registered:
                async with self._lock:
                    entry.active_leases -= 1
                    entry.last_used_at = time.monotonic()
                    self._capacity_changed.notify_all()
            if tenant_acquired:
                entry.tenant_gate.release()
            if background_acquired:
                entry.background_gate.release()
            if lease_started is not None:
                safe_histogram(
                    "database.session.lease_hold_seconds",
                    time.monotonic() - lease_started,
                    include_tenant=False,
                )
            if process_acquired:
                self._process_gate.release()

    async def evict_idle(self) -> int:
        if not (self.settings.enabled and self.settings.idle_eviction_enabled):
            return 0
        cutoff = time.monotonic() - self.settings.idle_ttl_seconds
        async with self._lock:
            evicted = [
                entry for entry in self._entries.values() if entry.last_used_at <= cutoff and self._can_evict(entry)
            ]
            for entry in evicted:
                self._remove_entry_locked(entry)
        await self._dispose_entries(evicted, reason="idle_ttl")
        return len(evicted)

    def _can_evict(self, entry: _TenantEntry) -> bool:
        return not entry.disposed and entry.pending_leases == 0 and entry.active_leases == 0 and entry.checked_out == 0

    def _remove_entry_locked(self, entry: _TenantEntry) -> None:
        entry.disposed = True
        self._entries.pop(entry.tenant_name, None)
        self.instances.pop(entry.tenant_name, None)
        self._capacity_changed.notify_all()

    async def _dispose_entries(self, entries: list[_TenantEntry], *, reason: str) -> None:
        for entry in entries:
            try:
                await entry.database.close()
            except Exception as exc:  # noqa: BLE001 -- one failed dispose must not strand the remaining engines
                logger.warning(
                    "Failed disposing tenant database",
                    event="database.registry.dispose_failed",
                    data={"reason": reason, **exception_log_data(exc)},
                    exc_info=True,
                )
            else:
                safe_increment("database.registry.dispose", tags=[f"reason:{reason}"], include_tenant=False)
                if reason != "shutdown":
                    safe_increment("database.registry.eviction", tags=[f"reason:{reason}"], include_tenant=False)
                logger.log(
                    logging.DEBUG if reason == "capacity" else logging.INFO,
                    "Tenant database disposed",
                    event="database.registry.tenant_disposed",
                    data={"reason": reason},
                )

    def _start_reaper_locked(self) -> None:
        if not (self.settings.enabled and self.settings.idle_eviction_enabled):
            return
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._run_reaper(), name="tenant-database-registry-reaper")

    async def _run_reaper(self) -> None:
        async for _tick in every(self.settings.sweep_interval_seconds):
            try:
                await self.evict_idle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 -- a transient sweep failure must not disable future eviction
                logger.error(
                    "Tenant database registry reaper sweep failed",
                    event="database.registry.reaper_failed",
                    data=exception_log_data(exc),
                    exc_info=True,
                )

    async def shutdown(self) -> None:
        async with self._lock:
            self._draining = True
            reaper_task, self._reaper_task = self._reaper_task, None
            self._capacity_changed.notify_all()
        try:
            if reaper_task is not None and not reaper_task.done():
                reaper_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reaper_task
        finally:
            # A reaper that cannot be stopped, e.g. one whose loop is closed, must not keep the engines open.
            await self._drain_and_dispose()

    async def _drain_and_dispose(self) -> None:
        deadline = time.monotonic() + self.settings.shutdown_timeout_seconds
        while True:
            async with self._lock:
                pending_leases = sum(entry.pending_leases for entry in self._entries.values())
                active_leases = sum(entry.active_leases for entry in self._entries.values())
                checked_out = sum(entry.checked_out for entry in self._entries.values())
                creating = len(self._creating)
            if (
                pending_leases == 0 and active_leases == 0 and checked_out == 0 and creating == 0
            ) or time.monotonic() >= deadline:
                break
            await asyncio.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

        async with self._lock:
            entries = list(self._entries.values())
            creation_tasks = [task for task in self._creation_tasks if not task.done()]
            for entry in entries:
                entry.closed_by_shutdown = True
                self._remove_entry_locked(entry)
        if pending_leases or active_leases or checked_out or creating:
            logger.warning(
                "Tenant database registry shutdown drain timed out",
                event="database.registry.shutdown_timeout",
                data={
                    "pending_leases": pending_leases,
                    "active_leases": active_leases,
                    "checked_out_connections": checked_out,
                    "initializations_in_progress": creating,
                },
            )
        current_task = asyncio.current_task()
        for task in creation_tasks:
            if task is not current_task:
                task.cancel()
        if creation_tasks:
            await asyncio.sleep(0)
        await self._dispose_entries(entries, reason="shutdown")

    async def reset_after_shutdown(self) -> bool:
        """Allow process-local test/application reinitialization after a complete shutdown."""
        async with self._lock:
            if self._entries or self._creating or self._creation_tasks:
                return False
            self._draining = False
            return True

    def reset_for_testing(self) -> None:
        """Drop loop-bound cache references between isolated pytest event loops."""
        if any(entry.pending_leases or entry.active_leases for entry in self._entries.values()):
            raise RuntimeError("Cannot reset tenant database registry with pending or active leases")
        if self._creating or self._creation_tasks:
            raise RuntimeError("Cannot reset tenant database registry during tenant initialization")
        reaper_task, self._reaper_task = self._reaper_task, None
        self.instances.clear()
        self._entries.clear()
        self._creation_locks.clear()
        self._creation_lock_users.clear()
        self._creating.clear()
        self._creation_tasks.clear()
        self._draining = False
        # Last, because it raises when the reaper's loop is already closed.
        if reaper_task is not None and not reaper_task.done():
            reaper_task.cancel()

    def detach_for_testing(self, tenant_name: str) -> TenantDatabase | None:
        """Detach one cached database so a test can dispose it on its current loop."""
        entry = self._entries.pop(tenant_name, None)
        database = self.instances.pop(tenant_name, None)
        if entry is not None:
            entry.disposed = True
        self._creation_locks.pop(tenant_name, None)
        return database
