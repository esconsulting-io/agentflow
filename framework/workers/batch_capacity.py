"""Process-wide admission control for long-lived batch worker tasks."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable
from functools import cache
import itertools
import os
import time

from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_gauge, safe_histogram, safe_increment

logger = get_logger()

DEFAULT_MAX_BACKGROUND_TASKS = 20
BACKGROUND_CAPACITY_ENV = "BATCH_WORKER_MAX_BACKGROUND_TASKS"


def batch_worker_background_capacity_limit() -> int:
    """Return the process-wide long-lived batch task limit."""
    value = os.environ.get(BACKGROUND_CAPACITY_ENV)
    if value is None:
        return DEFAULT_MAX_BACKGROUND_TASKS
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(f"{BACKGROUND_CAPACITY_ENV} must be a positive integer") from exc
    if parsed < 1:
        raise ValueError(f"{BACKGROUND_CAPACITY_ENV} must be a positive integer")
    return parsed


class BatchJobCapacityLease:
    """Identity-bearing ownership of one process-wide batch task slot."""

    __slots__ = ("_owner", "_released", "_token")

    def __init__(self, owner: BatchJobBackgroundCapacity, token: int) -> None:
        self._owner = owner
        self._token = token
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        """Release this exact lease once."""
        if self._released:
            return
        self._owner._release(self)
        self._released = True


class BatchJobBackgroundCapacity:
    """Fair process-wide capacity owner shared by tenant batch workers.

    Admission is non-blocking because queued PostgreSQL jobs remain the durable
    source of truth. Contending tenants are remembered in FIFO order, and a
    tenant that acquires a slot must rejoin at the tail before receiving another
    slot while peers are waiting.

    Methods contain no await points and are intended to be called from the one
    asyncio event loop that owns the worker process.
    """

    def __init__(self, limit: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        if limit < 1:
            raise ValueError("Batch job background capacity limit must be positive")
        self.limit = limit
        self._clock = clock
        self._next_token = itertools.count(1)
        self._leases: dict[int, BatchJobCapacityLease] = {}
        self._lease_details: dict[int, tuple[str, str, float]] = {}
        self._active_by_tenant: Counter[str] = Counter()
        self._waiting_tenants: deque[str] = deque()
        self._waiting_tenant_set: set[str] = set()
        self._wait_started_at: dict[str, float] = {}
        logger.info(
            "Configured process-wide batch background capacity",
            event="batch_background_capacity_configured",
            data={"capacity": limit, "environment_variable": BACKGROUND_CAPACITY_ENV},
        )
        self._emit_process_gauges()

    @classmethod
    def from_env(cls) -> BatchJobBackgroundCapacity:
        return cls(batch_worker_background_capacity_limit())

    @property
    def active_count(self) -> int:
        return len(self._leases)

    @property
    def waiting_tenant_count(self) -> int:
        return len(self._waiting_tenants)

    def active_for_tenant(self, tenant: str) -> int:
        return self._active_by_tenant[tenant]

    def waiting_tenants(self) -> tuple[str, ...]:
        return tuple(self._waiting_tenants)

    def try_acquire(self, *, tenant: str, operation: str) -> BatchJobCapacityLease | None:
        """Acquire immediately when capacity and the tenant's fair turn permit."""
        self._validate_identity(tenant=tenant, operation=operation)
        tenant_is_waiting = tenant in self._waiting_tenant_set
        tenant_has_turn = not self._waiting_tenants or self._waiting_tenants[0] == tenant
        if self.active_count >= self.limit or not tenant_has_turn:
            newly_waiting = self._enqueue_tenant(tenant)
            safe_increment(
                "worker.batch.background.deferred",
                tags=[f"tenant:{tenant}", f"operation:{operation}"],
                include_tenant=False,
            )
            if newly_waiting:
                logger.info(
                    "Deferred batch background work at process capacity",
                    event="batch_background_capacity_deferred",
                    data={
                        "tenant": tenant,
                        "operation": operation,
                        "active": self.active_count,
                        "capacity": self.limit,
                        "waiting_tenants": self.waiting_tenant_count,
                    },
                )
            self._emit_process_gauges()
            return None

        wait_started_at = self._remove_waiting_tenant(tenant) if tenant_is_waiting else None
        acquired_at = self._clock()
        token = next(self._next_token)
        lease = BatchJobCapacityLease(self, token)
        self._leases[token] = lease
        self._lease_details[token] = (tenant, operation, acquired_at)
        self._active_by_tenant[tenant] += 1

        if wait_started_at is not None:
            safe_histogram(
                "worker.batch.background.wait_ms",
                max(0.0, (acquired_at - wait_started_at) * 1000.0),
                tags=[f"tenant:{tenant}"],
                include_tenant=False,
            )
        safe_increment(
            "worker.batch.background.admitted",
            tags=[f"tenant:{tenant}", f"operation:{operation}"],
            include_tenant=False,
        )
        self._emit_state(tenant)
        return lease

    def finish_tenant_poll(self, *, tenant: str, keep_waiting: bool) -> None:
        """Discard a stale fair-turn entry when a poll found no deferred work."""
        if keep_waiting:
            return
        removed_at = self._remove_waiting_tenant(tenant)
        if removed_at is not None:
            self._emit_process_gauges()

    def _release(self, lease: BatchJobCapacityLease) -> None:
        owned_lease = self._leases.get(lease._token)
        if owned_lease is not lease:
            raise RuntimeError("Batch job capacity lease identity does not own an active slot")
        tenant, operation, acquired_at = self._lease_details.pop(lease._token)
        del self._leases[lease._token]
        self._active_by_tenant[tenant] -= 1
        if self._active_by_tenant[tenant] == 0:
            del self._active_by_tenant[tenant]
        safe_histogram(
            "worker.batch.background.lease_hold_ms",
            max(0.0, (self._clock() - acquired_at) * 1000.0),
            tags=[f"tenant:{tenant}", f"operation:{operation}"],
            include_tenant=False,
        )
        self._emit_state(tenant)

    def _enqueue_tenant(self, tenant: str) -> bool:
        if tenant in self._waiting_tenant_set:
            return False
        self._waiting_tenants.append(tenant)
        self._waiting_tenant_set.add(tenant)
        self._wait_started_at[tenant] = self._clock()
        return True

    def _remove_waiting_tenant(self, tenant: str) -> float | None:
        if tenant not in self._waiting_tenant_set:
            return None
        self._waiting_tenant_set.remove(tenant)
        self._waiting_tenants.remove(tenant)
        return self._wait_started_at.pop(tenant)

    def _emit_state(self, tenant: str) -> None:
        self._emit_process_gauges()
        safe_gauge(
            "worker.batch.background.active_by_tenant",
            self.active_for_tenant(tenant),
            tags=[f"tenant:{tenant}"],
            include_tenant=False,
        )

    def _emit_process_gauges(self) -> None:
        safe_gauge("worker.batch.background.capacity", self.limit, include_tenant=False)
        safe_gauge("worker.batch.background.active", self.active_count, include_tenant=False)
        safe_gauge(
            "worker.batch.background.waiting_tenants",
            self.waiting_tenant_count,
            include_tenant=False,
        )

    @staticmethod
    def _validate_identity(*, tenant: str, operation: str) -> None:
        if not tenant:
            raise ValueError("Batch job capacity admission requires a tenant")
        if not operation:
            raise ValueError("Batch job capacity admission requires an operation")


@cache
def get_batch_job_background_capacity() -> BatchJobBackgroundCapacity:
    """Return the default process-wide owner for standalone worker instances."""
    return BatchJobBackgroundCapacity.from_env()
