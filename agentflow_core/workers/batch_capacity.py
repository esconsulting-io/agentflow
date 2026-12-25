"""Process-wide admission control for long-lived batch worker tasks."""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import contextvars
from functools import cache
import itertools
import time

from agentflow_core.config.settings import settings
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_gauge, safe_histogram, safe_increment

logger = get_logger()

BACKGROUND_CAPACITY_ENV = "BATCH_WORKER_MAX_BACKGROUND_TASKS"
RESUME_POLL_SECONDS = 0.25
# The job id and lease of the worker task this context runs; set only by ``job_capacity_context``.
_job_capacity: contextvars.ContextVar[tuple[str, BatchJobCapacityLease] | None] = contextvars.ContextVar(
    "batch_job_capacity", default=None
)


def batch_worker_background_capacity_limit() -> int:
    """Return the validated process-wide long-lived batch task limit."""
    return settings.BATCH_WORKER_MAX_BACKGROUND_TASKS


class BatchJobCapacityLease:
    """Identity-bearing ownership of one process-wide batch task slot.

    A suspended lease keeps its identity but holds no slot until it resumes.
    """

    __slots__ = ("_operation", "_owner", "_released", "_suspended", "_tenant", "_token")

    def __init__(self, owner: BatchJobBackgroundCapacity, token: int, *, tenant: str, operation: str) -> None:
        self._owner = owner
        self._token = token
        self._tenant = tenant
        self._operation = operation
        self._released = False
        self._suspended = False

    @property
    def owner(self) -> BatchJobBackgroundCapacity:
        return self._owner

    def release(self) -> None:
        """Release this exact lease once; a suspended lease has no slot left to free."""
        if self._released:
            return
        if not self._suspended:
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

    def __init__(
        self, limit: int, *, tenant_limit: int | None = None, clock: Callable[[], float] = time.monotonic
    ) -> None:
        if limit < 1:
            raise ValueError("Batch job background capacity limit must be positive")
        if tenant_limit is not None and tenant_limit < 1:
            raise ValueError("Per-tenant batch capacity must be positive")
        self.tenant_limit = tenant_limit
        self.limit = limit
        self._clock = clock
        self._next_token = itertools.count(1)
        # Active slots by lease token: the lease and the clock reading when it took the slot.
        self._leases: dict[int, tuple[BatchJobCapacityLease, float]] = {}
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
        if not self._admit(tenant=tenant, operation=operation):
            return None
        lease = BatchJobCapacityLease(self, next(self._next_token), tenant=tenant, operation=operation)
        self._bind(lease)
        return lease

    def suspend(self, lease: BatchJobCapacityLease) -> None:
        """Free a held lease's slot while its job is idle; the lease keeps its identity.

        For a background manager waiting between agent turns, when it runs no
        model call or tool. Its worker task still owns the lease and releases it
        when the job ends, whether or not it resumed.
        """
        if lease._owner is not self or lease._released or lease._suspended:
            raise RuntimeError("Only a held batch job capacity lease can be suspended")
        self._release(lease)
        lease._suspended = True

    async def resume(self, lease: BatchJobCapacityLease) -> None:
        """Wait for a slot under the same fair admission as new jobs, then hold it with ``lease`` again."""
        if lease._owner is not self or lease._released or not lease._suspended:
            raise RuntimeError("Only a suspended batch job capacity lease can resume")
        while not self._admit(tenant=lease._tenant, operation=lease._operation):  # noqa: ASYNC110  # ASYNC-1[admission-poll]: fair-turn admission is re-evaluated on each poll
            await asyncio.sleep(RESUME_POLL_SECONDS)
        lease._token = next(self._next_token)
        lease._suspended = False
        self._bind(lease)

    def _admit(self, *, tenant: str, operation: str) -> bool:
        if (
            self.tenant_limit is not None
            and self.tenant_limit < self.limit
            and self.active_for_tenant(tenant) >= self.tenant_limit
        ):
            # A quota-bound tenant must never occupy the fair queue ahead of an eligible peer.
            self._remove_waiting_tenant(tenant)
            safe_increment("worker.batch.background.tenant_limit", tags=[f"tenant:{tenant}"], include_tenant=False)
            return False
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
            return False

        wait_started_at = self._remove_waiting_tenant(tenant) if tenant_is_waiting else None
        if wait_started_at is not None:
            safe_histogram(
                "worker.batch.background.wait_ms",
                max(0.0, (self._clock() - wait_started_at) * 1000.0),
                tags=[f"tenant:{tenant}"],
                include_tenant=False,
            )
        return True

    def _bind(self, lease: BatchJobCapacityLease) -> None:
        self._leases[lease._token] = (lease, self._clock())
        self._active_by_tenant[lease._tenant] += 1
        safe_increment(
            "worker.batch.background.admitted",
            tags=[f"tenant:{lease._tenant}", f"operation:{lease._operation}"],
            include_tenant=False,
        )
        self._emit_state(lease._tenant)

    def finish_tenant_poll(self, *, tenant: str, keep_waiting: bool) -> None:
        """Discard a stale fair-turn entry when a poll found no deferred work."""
        if keep_waiting:
            return
        removed_at = self._remove_waiting_tenant(tenant)
        if removed_at is not None:
            self._emit_process_gauges()

    def _release(self, lease: BatchJobCapacityLease) -> None:
        owned = self._leases.get(lease._token)
        if owned is None or owned[0] is not lease:
            raise RuntimeError("Batch job capacity lease identity does not own an active slot")
        acquired_at = self._leases.pop(lease._token)[1]
        tenant, operation = lease._tenant, lease._operation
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


def job_capacity_context(job_id: str, lease: BatchJobCapacityLease) -> contextvars.Context:
    """The context a worker runs one job's task in, so that job can idle its own slot."""
    context = contextvars.copy_context()
    context.run(_job_capacity.set, (job_id, lease))
    return context


@asynccontextmanager
async def idle_job_capacity(job_id: str) -> AsyncIterator[None]:
    """Free ``job_id``'s worker slot for the body, then wait fairly to hold it again.

    Only that job's own task finds its lease; tasks it spawns for other work see
    a different job id. A job run outside a worker holds no slot, so nothing is
    freed. When the body raises, the job is ending: the slot stays free and the
    worker releases the suspended lease.
    """
    bound = _job_capacity.get()
    if bound is None or bound[0] != job_id:
        yield
        return
    lease = bound[1]
    lease.owner.suspend(lease)
    yield
    await lease.owner.resume(lease)


@cache
def get_batch_job_background_capacity() -> BatchJobBackgroundCapacity:
    """Return the process-wide capacity owner shared by every tenant's batch worker."""
    limit = batch_worker_background_capacity_limit()
    tenant_limit = settings.BATCH_WORKER_MAX_BACKGROUND_TASKS_PER_TENANT
    return BatchJobBackgroundCapacity(limit, tenant_limit=limit if tenant_limit is None else tenant_limit)
