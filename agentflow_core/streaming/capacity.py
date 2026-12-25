"""SSE connection capacity: per-replica slot semaphore, fleet-wide Redis leases, and shutdown admission."""

import asyncio
import contextlib
from dataclasses import dataclass
import threading
import time
from typing import Any
import uuid

from agentflow_core.config.settings import LEGACY_MAX_SSE_CONNECTIONS, production_like_environment, settings
from agentflow_core.observability import metrics
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.redis_pool import get_shared_redis

logger = get_logger()

DISTRIBUTED_SSE_SLOT_KEY = "agentflow:sse:active_connections"
_DISTRIBUTED_SSE_SLOT_TTL_SECONDS = settings.SSE_CONNECTION_SLOT_TTL_SECONDS
if LEGACY_MAX_SSE_CONNECTIONS is not None:
    logger.warning(
        "MAX_SSE_CONNECTIONS is deprecated; set MAX_SSE_CONNECTIONS_PER_REPLICA and MAX_SSE_CONNECTIONS_FLEET",
        event="config.deprecated_setting",
        data={
            "setting": "MAX_SSE_CONNECTIONS",
            "replacements": ["MAX_SSE_CONNECTIONS_PER_REPLICA", "MAX_SSE_CONNECTIONS_FLEET"],
            "per_replica": settings.MAX_SSE_CONNECTIONS_PER_REPLICA,
            "fleet": settings.MAX_SSE_CONNECTIONS_FLEET,
        },
    )


@dataclass(frozen=True, slots=True)
class SseCapacityLimits:
    """Connection caps. ``per_replica`` bounds this process; the others are fleet-wide Redis leases."""

    per_replica: int
    fleet: int
    per_tenant: int
    per_user: int

    @classmethod
    def from_settings(cls) -> "SseCapacityLimits":
        return cls(
            per_replica=settings.MAX_SSE_CONNECTIONS_PER_REPLICA,
            fleet=settings.MAX_SSE_CONNECTIONS_FLEET,
            per_tenant=settings.MAX_SSE_CONNECTIONS_PER_TENANT,
            per_user=settings.MAX_SSE_CONNECTIONS_PER_USER,
        )


class SseCapacity:
    """One process's SSE admission state: its limits, local slot semaphore and shutdown flag.

    The local semaphore always bounds this replica. Production-like deployments also require the fleet-wide Redis
    admission; local environments may operate with only the per-replica limit when Redis is unavailable. The process
    admits through the module's ``sse_capacity``; tests replace that object to admit under other limits.
    """

    __slots__ = ("limits", "semaphore", "shutting_down")

    def __init__(self, limits: SseCapacityLimits, *, semaphore: asyncio.Semaphore | None = None) -> None:
        self.limits = limits
        self.semaphore = semaphore if semaphore is not None else asyncio.Semaphore(limits.per_replica)
        # Set by ``mark_sse_shutting_down`` at the top of the lifespan teardown so new SSE requests get an
        # immediate 503 instead of acquiring a slot that would be yanked out from under them.
        self.shutting_down = threading.Event()


def _record_sse_rejection(
    reason: str, *, active: int | None = None, limit: int | None = None, tenant_id: str | None = None
) -> None:
    # Admission precedes tool context setup. Correlate through the logger's
    # request ID; keep identity out of metric tags and never probe Redis again.
    data = {"reason": reason, "active": active, "limit": limit, "tenant_id": tenant_id}
    with contextlib.suppress(Exception):
        logger.warning("SSE admission refused", event="sse.capacity_rejected", data=data)
    with contextlib.suppress(Exception):
        metrics.safe_increment("sse.capacity_rejected", tags=[f"reason:{reason}"], include_tenant=False)


sse_capacity = SseCapacity(SseCapacityLimits.from_settings())
_SSELeaseToken = tuple[str, str]
_SSELeaseGroup = tuple[_SSELeaseToken, ...]
_DISTRIBUTED_SSE_RELEASE_TIMEOUT_SECONDS = 1.0


def _get_running_loop_or_none() -> asyncio.AbstractEventLoop | None:
    """Return the running event loop, or None when called outside one."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def mark_sse_shutting_down() -> None:
    """Flip the SSE shutdown flag so ``try_acquire_sse_slot`` rejects new streams.

    Call at the top of the application shutdown path (before worker tasks
    are cancelled and before ``drain_background_tasks``) so in-flight
    streams get the full drain window while new requests fail fast.
    """
    sse_capacity.shutting_down.set()


_DISTRIBUTED_SSE_ACQUIRE_ALL_SCRIPT = """
local now = tonumber(ARGV[1])
local stale_before = ARGV[2]
local ttl = tonumber(ARGV[3])
local acquired = {}

for i, key in ipairs(KEYS) do
    local limit = tonumber(ARGV[3 + ((i - 1) * 2) + 1])
    local lease_id = ARGV[3 + ((i - 1) * 2) + 2]
    redis.call('ZREMRANGEBYSCORE', key, '-inf', stale_before)
    local count = redis.call('ZCARD', key)
    if count >= limit then
        for acquired_index, acquired_lease_id in ipairs(acquired) do
            local acquired_key = KEYS[acquired_index]
            redis.call('ZREM', acquired_key, acquired_lease_id)
            local active_count = redis.call('ZCARD', acquired_key)
            if active_count <= 0 then
                redis.call('DEL', acquired_key)
            else
                redis.call('EXPIRE', acquired_key, ttl)
            end
        end
        if count == 0 then
            redis.call('DEL', key)
        else
            redis.call('EXPIRE', key, ttl)
        end
        return {0, i, count}
    end
    redis.call('ZADD', key, now, lease_id)
    redis.call('EXPIRE', key, ttl)
    acquired[i] = lease_id
end

return {1}
"""


async def _try_acquire_distributed_sse_slot(
    *,
    limits: SseCapacityLimits,
    tenant_id: str | None,
    user_id: str | None,
) -> tuple[bool, _SSELeaseGroup | None]:
    """Acquire fleet-wide global and scoped SSE slots when Redis is configured.

    The global slot is always acquired. A ``tenant_id`` adds the per-tenant
    slot, and ``tenant_id`` with ``user_id`` adds the per-user slot; ``None``
    skips that scope.
    """
    keys_and_limits: list[tuple[str, int]] = [(DISTRIBUTED_SSE_SLOT_KEY, limits.fleet)]
    if tenant_id:
        keys_and_limits.append((f"{DISTRIBUTED_SSE_SLOT_KEY}:tenant:{tenant_id}", limits.per_tenant))
    if tenant_id and user_id:
        keys_and_limits.append((f"{DISTRIBUTED_SSE_SLOT_KEY}:tenant:{tenant_id}:user:{user_id}", limits.per_user))

    reasons = ("global_capacity", "tenant_capacity", "user_capacity")
    redis = await get_shared_redis()
    if redis is None:
        if production_like_environment():
            _record_sse_rejection("coordination_unavailable", tenant_id=tenant_id)
            return False, None
        return True, None

    now = time.time()
    stale_before = now - _DISTRIBUTED_SSE_SLOT_TTL_SECONDS
    lease_tokens = [(key, uuid.uuid4().hex) for key, _limit in keys_and_limits]
    script_args: list[Any] = [now, stale_before, _DISTRIBUTED_SSE_SLOT_TTL_SECONDS]
    for (_key, limit), (_lease_key, lease_id) in zip(keys_and_limits, lease_tokens, strict=True):
        script_args.extend((limit, lease_id))
    try:
        keys = [key for key, _limit in keys_and_limits]
        script = redis.register_script(_DISTRIBUTED_SSE_ACQUIRE_ALL_SCRIPT)
        async with asyncio.timeout(1):
            result = await script(keys=keys, args=script_args)
    except asyncio.CancelledError:
        await _release_distributed_sse_slots(tuple(lease_tokens))
        raise
    except Exception as exc:  # noqa: BLE001 — reject production admissions, preserve explicit local operation
        await _release_distributed_sse_slots(tuple(lease_tokens))
        logger.warning(
            "Distributed SSE capacity check failed",
            event="sse.coordination_unavailable",
            data={"error_type": type(exc).__name__},
            exc_info=True,
        )
        if production_like_environment():
            _record_sse_rejection("coordination_unavailable", tenant_id=tenant_id)
            return False, None
        return True, None
    allowed = (result[0] if result else 0) if isinstance(result, (list, tuple)) else result
    if int(allowed or 0) != 1:
        index = int(result[1]) - 1
        _record_sse_rejection(
            reasons[index], active=int(result[2]), limit=keys_and_limits[index][1], tenant_id=tenant_id
        )
        return False, None
    return True, tuple(lease_tokens) if lease_tokens else None


async def _release_distributed_sse_slot(lease_token: _SSELeaseToken) -> bool:
    redis = await get_shared_redis()
    if redis is None:
        return True
    key, lease_id = lease_token
    try:
        await redis.zrem(key, lease_id)
    except Exception as exc:  # noqa: BLE001 — caller may need to fail closed
        logger.warning(
            "Distributed SSE slot release failed",
            event="sse.distributed_slot_release_failed",
            data=exception_log_data(exc),
            exc_info=True,
        )
        return False
    try:
        active_count = int(await redis.zcard(key))
        if active_count <= 0:
            await redis.delete(key)
        else:
            await redis.expire(key, _DISTRIBUTED_SSE_SLOT_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001 — stale-lease cleanup is the backstop
        logger.warning(
            "Distributed SSE slot cleanup failed after release",
            event="sse.distributed_slot_cleanup_failed",
            data=exception_log_data(exc),
            exc_info=True,
        )
    return True


async def _release_distributed_sse_slots(lease_tokens: _SSELeaseGroup) -> None:
    """Best-effort bounded cleanup for one lease's exact Redis tokens."""
    try:
        async with asyncio.timeout(_DISTRIBUTED_SSE_RELEASE_TIMEOUT_SECONDS):
            for lease_token in lease_tokens:
                await _release_distributed_sse_slot(lease_token)
    except asyncio.TimeoutError:
        logger.warning(
            "Distributed SSE slot release timed out; stale leases will expire by TTL",
            event="sse.distributed_slot_release_timeout",
            data={"lease_count": len(lease_tokens)},
        )


def _schedule_distributed_sse_slot_release(lease_tokens: _SSELeaseGroup) -> asyncio.Task[Any] | None:
    """Detach Redis cleanup from stream cancellation while keeping shutdown drain aware of it."""
    if not lease_tokens or _get_running_loop_or_none() is None:
        return None
    cleanup = _release_distributed_sse_slots(lease_tokens)
    try:
        return fire_and_forget(cleanup, description="distributed SSE slot release")
    except RuntimeError:
        cleanup.close()
        return None


@dataclass(slots=True)
class SseSlotLease:
    """Identity-bearing ownership of one local slot and its exact Redis leases."""

    semaphore: asyncio.Semaphore
    distributed_tokens: _SSELeaseGroup = ()
    _released: bool = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        """Release local capacity exactly once and detach bounded Redis cleanup.

        The idempotence decision and semaphore release contain no await points,
        so concurrent callers cannot increment local capacity twice. Redis
        cleanup is intentionally best effort: it is cancellation-independent,
        bounded, and backed by the distributed lease TTL.
        """
        if self._released:
            return
        self._released = True
        self.semaphore.release()
        _schedule_distributed_sse_slot_release(self.distributed_tokens)


async def try_acquire_sse_slot(
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> SseSlotLease | None:
    """Non-blocking attempt to reserve an SSE connection slot.

    Returns an identity-bearing lease if a slot was acquired (caller MUST
    ensure the response eventually releases it). Returns None at capacity, or
    immediately if the process is shutting down so new requests get a 503
    instead of racing the drain window.

    Endpoint handlers acquire the slot before request context is set, so they
    pass ``tenant_id`` and ``user_id`` explicitly. ``None`` skips the
    corresponding per-tenant or per-user cap.
    """
    capacity = sse_capacity
    if capacity.shutting_down.is_set():
        _record_sse_rejection("shutting_down", tenant_id=tenant_id)
        return None
    try:
        acquired_semaphore = capacity.semaphore
        await asyncio.wait_for(acquired_semaphore.acquire(), timeout=0.01)
    except asyncio.TimeoutError:
        _record_sse_rejection("local_capacity", limit=capacity.limits.per_replica, tenant_id=tenant_id)
        return None
    try:
        allowed, lease_ids = await _try_acquire_distributed_sse_slot(
            limits=capacity.limits, tenant_id=tenant_id, user_id=user_id
        )
    except BaseException:
        acquired_semaphore.release()
        raise
    if not allowed:
        acquired_semaphore.release()
        return None
    return SseSlotLease(
        semaphore=acquired_semaphore,
        distributed_tokens=lease_ids or (),
    )
