"""Request-level idempotency / deduplication helper.

Protects ``chat_with_agent`` (and other LLM-spending entry points) from
duplicate LLM calls triggered by client retries. When a client sends
request A, network drops mid-response, and the client retries, the
second request arrives with the same ``(conversation_id, message_id)``
tuple. This layer ensures the LLM only runs once per such tuple.

Design
------

This is a **short-lived lock**, not a response cache. We do not replay
the original response to the retrying client — we just prevent the
second LLM call from firing while the first is still processing.

The lock is keyed on ``(tenant_id, conversation_id, message_id)`` so
every scope is correctly isolated. It uses Redis ``SET NX PX`` for
atomic cluster-wide acquisition with a TTL. Local locking is used only
when Redis is not configured. A configured Redis failure is surfaced
instead of risking duplicate execution across workers.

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
        # Optional early release — TTL covers stalls either way. Capture and
        # pass the owner token if cleanup may happen from a different task.
        await release_request_lock(tenant_id, conversation_id, message_id)
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass
import math
import time
from typing import Any
import uuid

from config import settings as config_settings
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_REQUEST_LOCK_TTL_SEC = 30  # Default lock lifetime
_REQUEST_LOCK_REDIS_TIMEOUT_SECONDS = 1.0
_FALLBACK_MAX_ENTRIES = 10_000
REQUEST_LOCK_RETRY_AFTER_SECONDS = 1
REQUEST_LOCK_UNAVAILABLE_MESSAGE = "Request coordination is temporarily unavailable. Retry shortly."

# In-process lock used only when Redis is not configured. Values are
# ``(expires_at_monotonic, owner_token)``.
_local_locks: OrderedDict[str, tuple[float, str]] = OrderedDict()
_current_lock_tokens: ContextVar[dict[str, str] | None] = ContextVar("request_dedup_lock_tokens", default=None)


class RequestLockUnavailable(RuntimeError):
    """Raised when a configured request-lock backend cannot confirm ownership."""

    def __init__(self, *, retry_after_seconds: int = REQUEST_LOCK_RETRY_AFTER_SECONDS) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(REQUEST_LOCK_UNAVAILABLE_MESSAGE)


def _build_key(tenant_id: str | None, conversation_id: str, message_id: str) -> str:
    """Compose a Redis key that isolates locks by (tenant, conv, msg)."""
    tenant = tenant_id.strip() if isinstance(tenant_id, str) and tenant_id.strip() else "_"
    return f"agentflow_request_lock:{tenant}:{conversation_id}:{message_id}"


async def _get_redis() -> Any | None:
    from framework.utils.redis_pool import get_shared_redis

    return await get_shared_redis()


def _remember_lock_token(key: str, token: str) -> None:
    tokens = dict(_current_lock_tokens.get() or {})
    tokens[key] = token
    _current_lock_tokens.set(tokens)


def _current_lock_token(key: str) -> str | None:
    return (_current_lock_tokens.get() or {}).get(key)


def _forget_lock_token(key: str, token: str | None) -> None:
    tokens = dict(_current_lock_tokens.get() or {})
    if token is None or tokens.get(key) == token:
        tokens.pop(key, None)
        _current_lock_tokens.set(tokens)


def _new_owner_token() -> str:
    return uuid.uuid4().hex


def get_request_lock_owner_token(
    *,
    tenant_id: str | None,
    conversation_id: str,
    message_id: str,
) -> str | None:
    """Return the current task's owner token for a held request lock."""
    if not conversation_id or not message_id:
        return None
    return _current_lock_token(_build_key(tenant_id, conversation_id, message_id))


def _local_acquire(key: str, ttl_sec: float) -> bool:
    """Acquire a lock in the per-process fallback map.

    Returns True when the lock is newly acquired, False when another
    caller already holds it and it is not yet expired.
    """
    now = time.monotonic()
    # Opportunistic cleanup: drop expired entries while we're walking the
    # front of the OrderedDict. Avoids an unbounded scan on every call.
    while _local_locks:
        oldest_key, (oldest_expiry, _) = next(iter(_local_locks.items()))
        if oldest_expiry > now:
            break
        _local_locks.pop(oldest_key, None)

    existing_entry = _local_locks.get(key)
    existing_expiry = existing_entry[0] if existing_entry is not None else None
    if existing_expiry is not None and existing_expiry > now:
        return False

    # Re-acquiring an expired entry that wasn't cleaned up by the
    # front-only scan (because a non-expired entry precedes it): drop
    # it first so the re-insert lands at the tail. This preserves the
    # "entries ordered by expiry" invariant the cleanup scan depends
    # on, so genuinely-expired entries behind it stay reachable.
    if existing_entry is not None:
        _local_locks.pop(key, None)

    # Bounded growth: drop oldest entry if we're at the cap.
    while len(_local_locks) >= _FALLBACK_MAX_ENTRIES:
        _local_locks.popitem(last=False)

    token = _new_owner_token()
    _local_locks[key] = (now + ttl_sec, token)
    _remember_lock_token(key, token)
    return True


def _local_release(key: str, owner_token: str | None = None) -> None:
    token = owner_token or _current_lock_token(key)
    if token is None:
        return
    existing_entry = _local_locks.get(key)
    if existing_entry is not None and existing_entry[1] == token:
        _local_locks.pop(key, None)
    _forget_lock_token(key, token)


async def _compare_and_delete_redis_lock(redis_client: Any, key: str, owner_token: str) -> None:
    async with asyncio.timeout(_REQUEST_LOCK_REDIS_TIMEOUT_SECONDS):
        await redis_client.eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
            1,
            key,
            owner_token,
        )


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

    Redis ``SET NX PX`` is used when configured for atomic cluster-wide
    acquisition. A configured Redis error raises
    :class:`RequestLockUnavailable` because the command may have reached
    Redis even when its response did not reach this process.

    A per-process lock is used only when Redis is not configured.
    """
    if not conversation_id or not message_id:
        # Missing IDs can't be deduped — let the caller proceed and
        # downstream validation surface the actual error.
        return True

    key = _build_key(tenant_id, conversation_id, message_id)
    try:
        redis_client = await _get_redis()
    except Exception as exc:
        if config_settings.REDIS_URL:
            raise RequestLockUnavailable from exc
        redis_client = None
    if redis_client is None and config_settings.REDIS_URL:
        raise RequestLockUnavailable
    if redis_client is not None:
        # Use ``PX`` (millisecond expiry) so sub-second TTLs — which
        # real callers won't pass but tests do, and ``ttl_sec`` is
        # typed as ``float`` — don't get truncated to zero by
        # ``int(0.5)`` and rejected by Redis with "ERR invalid expire
        # time". Clamp to >= 1ms so values like 0 still round to the
        # smallest valid expiry instead of tripping the same error.
        ttl_ms = max(1, int(round(ttl_sec * 1000)))
        owner_token = _new_owner_token()
        try:
            # SET key value NX PX ttl — atomic "set if not exists with TTL".
            # The value is this request's owner token so release can do a
            # compare-and-delete and only ever drop its OWN lock.
            async with asyncio.timeout(_REQUEST_LOCK_REDIS_TIMEOUT_SECONDS):
                acquired = await redis_client.set(key, owner_token, px=ttl_ms, nx=True)
            if acquired:
                _remember_lock_token(key, owner_token)
                _emit_metric("acquired", "redis")
                return True
            _emit_metric("duplicate", "redis")
            return False
        except asyncio.CancelledError:
            try:
                await _compare_and_delete_redis_lock(redis_client, key, owner_token)
            except Exception as cleanup_error:  # noqa: BLE001 — the Redis TTL remains the cancellation backstop.
                logger.warning(f"Request-dedup: cancelled acquire cleanup failed ({key}): {cleanup_error}")
            raise
        except Exception as e:
            logger.warning(f"Request-dedup: Redis acquire failed ({key}): {e}")
            try:
                await _compare_and_delete_redis_lock(redis_client, key, owner_token)
            except Exception as cleanup_error:  # noqa: BLE001 — an unconfirmed lock must report its full TTL.
                logger.warning(f"Request-dedup: Redis ambiguous acquire cleanup failed ({key}): {cleanup_error}")
                raise RequestLockUnavailable(retry_after_seconds=max(1, math.ceil(ttl_sec))) from e
            raise RequestLockUnavailable from e

    acquired = _local_acquire(key, ttl_sec)
    _emit_metric("acquired" if acquired else "duplicate", "local")
    return acquired


async def release_request_lock(
    tenant_id: str | None,
    conversation_id: str,
    message_id: str,
    *,
    owner_token: str | None = None,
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
    token = owner_token or _current_lock_token(key)
    try:
        redis_client = await _get_redis()
        if redis_client is not None and token:
            try:
                # Compare-and-delete: only drop the key if its value is
                # still THIS request's token. Without the guard, a late
                # or retried release could delete a *different* in-flight
                # request's lock (lost mutual exclusion → double-process).
                await _compare_and_delete_redis_lock(redis_client, key, token)
            except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
                logger.debug(f"Request-dedup: Redis release failed ({key}): {e}")
    finally:
        _local_release(key, owner_token=token)


@dataclass
class RequestLockLease:
    """A held request-dedup lock with idempotent release.

    Bundles the ``(tenant_id, conversation_id, message_id, owner_token)``
    identity that ``release_request_lock`` needs so it can be threaded as one
    value instead of as a separate acquired-flag / key-tuple / owner-token
    triple. ``release()`` is idempotent (guarded by ``released``) so the same
    lease can be released from whichever exit path reaches it first — request
    handler or detached consumer — without a double compare-and-delete.
    """

    tenant_id: str | None
    conversation_id: str
    message_id: str
    owner_token: str | None = None
    released: bool = False

    async def release(self) -> None:
        if self.released:
            return
        self.released = True
        await release_request_lock(
            self.tenant_id,
            self.conversation_id,
            self.message_id,
            owner_token=self.owner_token,
        )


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
    _local_locks.clear()
    _current_lock_tokens.set({})
