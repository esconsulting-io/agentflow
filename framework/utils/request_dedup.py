"""Request-level idempotency / deduplication helper.

Protects ``chat_with_agent`` (and other LLM-spending entry points) from
duplicate LLM calls triggered by client retries. When a client sends
request A, network drops mid-response, and the client retries, the
second request arrives with the same ``(conversation_id, message_id)``
tuple. Without this layer, the LLM runs twice and costs double.

Design
------

This is a **short-lived lock**, not a response cache. We do not replay
the original response to the retrying client — we just prevent the
second LLM call from firing while the first is still processing.

The lock is keyed on ``(tenant_id, conversation_id, message_id)`` so
every scope is correctly isolated. It uses Redis ``SET NX EX`` for
atomic cluster-wide acquisition with a TTL. When Redis is unavailable,
falls back to a per-process in-memory lock — correct for a single
worker, best-effort for multi-worker deployments without Redis.

The TTL is deliberately short (30 s): long enough that most client
retries land inside the window and get properly deduped, short enough
that a failed/stalled original doesn't block a legitimate retry for
very long. Server-side errors that release the lock earlier should
call :func:`release_request_lock` to avoid the full TTL wait on
subsequent retries.

Usage
-----

    acquired = await try_acquire_request_lock(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        message_id=message_id,
        ttl_sec=30,
    )
    if not acquired:
        raise HTTPException(status_code=409, detail="...")
    try:
        ... # run the LLM
    finally:
        # Optional early release — TTL covers stalls either way.
        await release_request_lock(tenant_id, conversation_id, message_id)
"""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_REQUEST_LOCK_TTL_SEC = 30  # Default lock lifetime
_FALLBACK_MAX_ENTRIES = 10_000

# In-process fallback when Redis is unavailable.
_local_locks: OrderedDict[str, float] = OrderedDict()

# Lazy-initialised Redis client; None when REDIS_URL is unset.
_redis_client: Any | None = None
_redis_checked = False


def _build_key(tenant_id: str | None, conversation_id: str, message_id: str) -> str:
    """Compose a Redis key that isolates locks by (tenant, conv, msg)."""
    tenant = tenant_id.strip() if isinstance(tenant_id, str) and tenant_id.strip() else "_"
    return f"agentflow_request_lock:{tenant}:{conversation_id}:{message_id}"


async def _get_redis() -> Any | None:
    """Lazy-load a Redis client. Returns None when REDIS_URL is unset or
    when the Redis library is not available.
    """
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    _redis_checked = True
    try:
        from config.settings import REDIS_URL
    except Exception:  # noqa: BLE001 — config import is infallible in practice
        return None
    if not REDIS_URL:
        return None
    try:
        import redis.asyncio as aioredis  # type: ignore[import-not-found]

        _redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
        logger.info("Request-dedup lock: Redis-backed (%s)", REDIS_URL.split("@")[-1])
    except Exception as e:  # noqa: BLE001 — Redis is optional
        logger.warning("Request-dedup lock: Redis unavailable, using in-memory fallback: %s", e)
        _redis_client = None
    return _redis_client


def _local_acquire(key: str, ttl_sec: float) -> bool:
    """Acquire a lock in the per-process fallback map.

    Returns True when the lock is newly acquired, False when another
    caller already holds it and it is not yet expired.
    """
    now = time.time()
    # Opportunistic cleanup: drop expired entries while we're walking the
    # front of the OrderedDict. Avoids an unbounded scan on every call.
    while _local_locks:
        oldest_key, oldest_expiry = next(iter(_local_locks.items()))
        if oldest_expiry > now:
            break
        _local_locks.pop(oldest_key, None)

    existing = _local_locks.get(key)
    if existing is not None and existing > now:
        return False

    # Re-acquiring an expired entry that wasn't cleaned up by the
    # front-only scan (because a non-expired entry precedes it): drop
    # it first so the re-insert lands at the tail. Without this, the
    # key stays at its old position with a new expiry — which breaks
    # the "entries ordered by expiry" invariant the cleanup scan
    # depends on, and causes genuinely-expired entries behind it to
    # accumulate forever.
    if existing is not None:
        _local_locks.pop(key, None)

    # Bounded growth: drop oldest entry if we're at the cap.
    while len(_local_locks) >= _FALLBACK_MAX_ENTRIES:
        _local_locks.popitem(last=False)

    _local_locks[key] = now + ttl_sec
    return True


def _local_release(key: str) -> None:
    _local_locks.pop(key, None)


def _local_mirror(key: str, ttl_sec: float) -> None:
    """Unconditionally write an entry to the local fallback map.

    Used by ``try_acquire_request_lock`` to mirror a successful Redis
    acquire so a subsequent retry during a mid-request Redis outage
    still sees the in-flight state locally. Unlike ``_local_acquire``,
    this never rejects on existing state — Redis is authoritative for
    cluster-wide acquisition, so the local mirror must always match.
    """
    now = time.time()
    # Pop first so the re-insert lands at the tail, preserving the
    # "entries ordered by expiry" invariant the cleanup scan depends on.
    _local_locks.pop(key, None)
    # Bounded growth: drop oldest entry if we're at the cap.
    while len(_local_locks) >= _FALLBACK_MAX_ENTRIES:
        _local_locks.popitem(last=False)
    _local_locks[key] = now + ttl_sec


async def try_acquire_request_lock(
    *,
    tenant_id: str | None,
    conversation_id: str,
    message_id: str,
    ttl_sec: float = _REQUEST_LOCK_TTL_SEC,
) -> bool:
    """Attempt to acquire a short-lived lock for the request key.

    Returns True when the caller acquired the lock and should proceed,
    False when a duplicate request is already in flight and the caller
    should reject with HTTP 409.

    Redis ``SET NX EX`` is used when available for atomic cluster-wide
    acquisition. Falls back to a per-process lock dict when Redis is
    unavailable — correct for a single worker, best-effort for
    multi-worker deployments without Redis.

    Any Redis error falls through to local acquisition so cache
    infrastructure failures don't block valid requests.
    """
    if not conversation_id or not message_id:
        # Missing IDs can't be deduped — let the caller proceed and
        # downstream validation surface the actual error.
        return True

    key = _build_key(tenant_id, conversation_id, message_id)
    redis_client = await _get_redis()
    if redis_client is not None:
        # Use ``PX`` (millisecond expiry) so sub-second TTLs — which
        # real callers won't pass but tests do, and ``ttl_sec`` is
        # typed as ``float`` — don't get truncated to zero by
        # ``int(0.5)`` and rejected by Redis with "ERR invalid expire
        # time". Clamp to >= 1ms so values like 0 still round to the
        # smallest valid expiry instead of tripping the same error.
        ttl_ms = max(1, int(round(ttl_sec * 1000)))
        try:
            # SET key value NX PX ttl — atomic "set if not exists with TTL"
            acquired = await redis_client.set(key, "1", px=ttl_ms, nx=True)
            if acquired:
                # Mirror the Redis acquire into the local map so a
                # subsequent retry that lands during a mid-request Redis
                # outage still sees the in-flight state. Without this,
                # Redis instability (exactly the condition that triggers
                # client retries) would defeat the dedup guarantee:
                # retry's Redis SET raises → falls through to
                # ``_local_acquire`` which finds an empty map and
                # happily returns True → duplicate request is allowed.
                # Uses ``_local_mirror`` (not ``_local_acquire``) so Redis
                # is always authoritative and we never reject on stale
                # local state.
                _local_mirror(key, ttl_sec)
                _emit_metric("acquired", "redis")
                return True
            _emit_metric("duplicate", "redis")
            return False
        except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
            logger.warning("Request-dedup: Redis acquire failed (%s): %s", key, e)
            # Fall through to local acquire so we still give SOME protection.

    acquired = _local_acquire(key, ttl_sec)
    _emit_metric("acquired" if acquired else "duplicate", "local")
    return acquired


async def release_request_lock(
    tenant_id: str | None,
    conversation_id: str,
    message_id: str,
) -> None:
    """Release a previously-acquired request lock.

    Optional: the TTL alone is sufficient for correctness. Call this on
    completion or known-terminal errors to free the slot sooner so
    legitimate retries don't wait out the full TTL.

    Fire-and-forget: swallow any Redis error.
    """
    if not conversation_id or not message_id:
        return
    key = _build_key(tenant_id, conversation_id, message_id)
    redis_client = await _get_redis()
    if redis_client is not None:
        try:
            await redis_client.delete(key)
        except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
            logger.debug("Request-dedup: Redis release failed (%s): %s", key, e)
    _local_release(key)


def _emit_metric(outcome: str, backend: str) -> None:
    """Emit a ``request_dedup`` counter for every acquire attempt.

    Tags:
    - ``outcome:{acquired|duplicate}``
    - ``backend:{redis|local}``

    Fire-and-forget so a broken metrics client can't break request handling.
    """
    try:
        from framework.observability.metrics import MetricsClient

        MetricsClient.get().increment(
            "request_dedup",
            tags=[f"outcome:{outcome}", f"backend:{backend}"],
        )
    except Exception:  # noqa: BLE001 — fire-and-forget: metric failures must never break request handling or leak locks
        pass


def _reset_for_testing() -> None:
    """Drop all in-process state. Tests call this between cases."""
    global _redis_client, _redis_checked
    _local_locks.clear()
    _redis_client = None
    _redis_checked = False
