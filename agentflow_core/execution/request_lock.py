"""Request-level idempotency / deduplication lock.

Protects ``chat_with_agent`` (and other LLM-spending entry points) from
duplicate LLM calls triggered by client retries. When a client sends
request A, network drops mid-response, and the client retries, the
second request arrives with the same ``(conversation_id, message_id)``
tuple. This layer ensures the LLM only runs once per such tuple.

Design
------

This is a **lock**, not a response cache. We do not replay the original
response to the retrying client — we just prevent the second LLM call
from firing while the first is still processing.

The lock is keyed on ``(tenant_id, conversation_id, message_id)``; all
three are required. It uses Redis ``SET NX PX`` for atomic cluster-wide
acquisition, storing this request's owner token as the value. Local
locking is used only when Redis is not configured. A configured Redis
failure raises :class:`RequestLockUnavailable` instead of risking
duplicate execution across workers.

The caller chooses the lock lifetime: 30 s by default, while streaming
endpoints hold it for the stream's maximum duration (see
``app/endpoints/direct_runs.py``) and non-streaming chat for
``NON_STREAM_REQUEST_LOCK_TTL_SEC`` (``app/agent_start_service.py``). The TTL bounds how long a stalled
original can block a retry; releasing the lease on completion or on a
known terminal error frees the slot sooner.

Acquisition returns a :class:`RequestLockLease` carrying the owner token.
Releasing that lease is the only way to release the lock, and it only ever
drops the lock it owns.

Usage
-----

    lease = await try_acquire_request_lock(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        message_id=message_id,
        ttl_sec=30,
    )
    if lease is None:
        raise HTTPException(status_code=409, detail="...")
    try:
        ... # run the LLM
    finally:
        await lease.release()
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import math
import time
from typing import Any
import uuid

from agentflow_core.config.settings import settings as config_settings
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.redis_pool import get_shared_redis
from agentflow_core.utils.redis_scripts import get_redis_script

logger = get_logger()

CONVERSATION_TURN_LOCK_MESSAGE = "__agentflow_conversation_turn__"

_REQUEST_LOCK_TTL_SEC = 30  # Default lock lifetime
REQUEST_LOCK_REDIS_TIMEOUT_SECONDS = 1.0
_FALLBACK_MAX_ENTRIES = 10_000
_REQUEST_LOCK_RETRY_AFTER_SECONDS = 1
REQUEST_LOCK_UNAVAILABLE_MESSAGE = "Request coordination is temporarily unavailable. Retry shortly."


class _FallbackLocks:
    """In-process locks used only when Redis is not configured, oldest first, at most _FALLBACK_MAX_ENTRIES."""

    __slots__ = ("entries",)

    def __init__(self) -> None:
        # Values are ``(expires_at_monotonic, owner_token)``.
        self.entries: OrderedDict[str, tuple[float, str]] = OrderedDict()


_local = _FallbackLocks()


class RequestLockUnavailable(RuntimeError):
    """Raised when a configured request-lock backend cannot confirm ownership."""

    def __init__(self, *, retry_after_seconds: int = _REQUEST_LOCK_RETRY_AFTER_SECONDS) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(REQUEST_LOCK_UNAVAILABLE_MESSAGE)


def _build_key(tenant_id: str, conversation_id: str, message_id: str) -> str:
    """Compose a Redis key that isolates locks by (tenant, conv, msg)."""
    if not tenant_id:
        raise ValueError("tenant_id is required for a request lock")
    if not conversation_id:
        raise ValueError("conversation_id is required for a request lock")
    if not message_id:
        raise ValueError("message_id is required for a request lock")
    return f"agentflow_request_lock:{tenant_id}:{conversation_id}:{message_id}"


def _new_owner_token() -> str:
    return uuid.uuid4().hex


def _local_acquire(key: str, ttl_sec: float) -> str | None:
    """Acquire a lock in the per-process map.

    Returns the new owner token when the lock is acquired, ``None`` when
    another caller already holds it and it is not yet expired.
    """
    now = time.monotonic()
    # Opportunistic cleanup: drop expired entries while we're walking the
    # front of the OrderedDict. Avoids an unbounded scan on every call.
    while _local.entries:
        oldest_key, (oldest_expiry, _) = next(iter(_local.entries.items()))
        if oldest_expiry > now:
            break
        _local.entries.pop(oldest_key, None)

    existing_entry = _local.entries.get(key)
    existing_expiry = existing_entry[0] if existing_entry is not None else None
    if existing_expiry is not None and existing_expiry > now:
        return None

    # Re-acquiring an expired entry that wasn't cleaned up by the
    # front-only scan (because a non-expired entry precedes it): drop
    # it first so the re-insert lands at the tail. This preserves the
    # "entries ordered by expiry" invariant the cleanup scan depends
    # on, so genuinely-expired entries behind it stay reachable.
    if existing_entry is not None:
        _local.entries.pop(key, None)

    # Bounded growth: drop oldest entry if we're at the cap.
    while len(_local.entries) >= _FALLBACK_MAX_ENTRIES:
        _local.entries.popitem(last=False)

    token = _new_owner_token()
    _local.entries[key] = (now + ttl_sec, token)
    return token


def _local_release(key: str, owner_token: str) -> None:
    existing_entry = _local.entries.get(key)
    if existing_entry is not None and existing_entry[1] == owner_token:
        _local.entries.pop(key, None)


async def _compare_and_delete_redis_lock(redis_client: Any, key: str, owner_token: str) -> None:
    async with asyncio.timeout(REQUEST_LOCK_REDIS_TIMEOUT_SECONDS):
        await get_redis_script(
            redis_client,
            "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
        )(keys=[key], args=[owner_token])


async def _release_lock(tenant_id: str, conversation_id: str, message_id: str, *, owner_token: str) -> None:
    """Drop the lock only if ``owner_token`` still owns it; tolerate Redis errors (the TTL is the backstop)."""
    key = _build_key(tenant_id, conversation_id, message_id)
    try:
        redis_client = await get_shared_redis()
        if redis_client is not None:
            try:
                # Compare-and-delete: only drop the key if its value is
                # still THIS request's token. Without the guard, a late
                # or retried release could delete a *different* in-flight
                # request's lock (lost mutual exclusion → double-process).
                await _compare_and_delete_redis_lock(redis_client, key, owner_token)
            except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
                logger.debug(
                    "Request-dedup: Redis release failed",
                    event="request_lock.release_failed",
                    data={"key": key, **exception_log_data(e)},
                    exc_info=True,
                )
    finally:
        _local_release(key, owner_token)


@dataclass
class RequestLockLease:
    """A held request-dedup lock with idempotent release.

    Carries the ``(tenant_id, conversation_id, message_id, owner_token)``
    identity of the lock it holds, so it can be threaded as one value and
    released from any task. ``release()`` is idempotent (guarded by
    ``released``) so the same lease can be released from whichever exit path
    reaches it first — request handler or detached consumer — without a
    double compare-and-delete.
    """

    tenant_id: str
    conversation_id: str
    message_id: str
    owner_token: str
    released: bool = False

    async def release(self) -> None:
        if self.released:
            return
        self.released = True
        await _release_lock(
            self.tenant_id,
            self.conversation_id,
            self.message_id,
            owner_token=self.owner_token,
        )


async def try_acquire_request_lock(
    *,
    tenant_id: str,
    conversation_id: str,
    message_id: str,
    ttl_sec: float = _REQUEST_LOCK_TTL_SEC,
) -> RequestLockLease | None:
    """Attempt to acquire the lock for the request key.

    Returns the held lease when the caller acquired the lock and should
    proceed, ``None`` when a duplicate request is already in flight and the
    caller should reject with HTTP 409. Raises ``ValueError`` when any key
    part is empty.

    Redis ``SET NX PX`` is used when configured for atomic cluster-wide
    acquisition. A configured Redis error raises
    :class:`RequestLockUnavailable` because the command may have reached
    Redis even when its response did not reach this process.

    A per-process lock is used only when Redis is not configured.
    """
    key = _build_key(tenant_id, conversation_id, message_id)
    redis_client = await get_shared_redis()
    if redis_client is None and config_settings.REDIS_URL:
        raise RequestLockUnavailable
    if redis_client is not None:
        # ``PX`` keeps sub-second TTLs exact; the 1 ms floor keeps Redis from rejecting a zero expiry.
        ttl_ms = max(1, int(round(ttl_sec * 1000)))
        owner_token = _new_owner_token()
        try:
            # SET key value NX PX ttl — atomic "set if not exists with TTL".
            # The value is this request's owner token so release can do a
            # compare-and-delete and only ever drop its OWN lock.
            async with asyncio.timeout(REQUEST_LOCK_REDIS_TIMEOUT_SECONDS):
                acquired = await redis_client.set(key, owner_token, px=ttl_ms, nx=True)
            if acquired:
                safe_increment("request_dedup", tags=["outcome:acquired", "backend:redis"])
                return RequestLockLease(
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    owner_token=owner_token,
                )
            safe_increment("request_dedup", tags=["outcome:duplicate", "backend:redis"])
            return None
        except asyncio.CancelledError:
            try:
                await _compare_and_delete_redis_lock(redis_client, key, owner_token)
            except Exception as cleanup_error:  # noqa: BLE001 — the Redis TTL remains the cancellation backstop.
                logger.warning(
                    "Request-dedup: cancelled acquire cleanup failed",
                    event="request_lock.cancelled_acquire_cleanup_failed",
                    data={"key": key, **exception_log_data(cleanup_error)},
                    exc_info=True,
                )
            raise
        except Exception as e:
            logger.warning(
                "Request-dedup: Redis acquire failed",
                event="request_lock.acquire_failed",
                data={"key": key, **exception_log_data(e)},
            )
            try:
                await _compare_and_delete_redis_lock(redis_client, key, owner_token)
            except Exception as cleanup_error:  # noqa: BLE001 — an unconfirmed lock must report its full TTL.
                logger.warning(
                    "Request-dedup: Redis ambiguous acquire cleanup failed",
                    event="request_lock.ambiguous_acquire_cleanup_failed",
                    data={"key": key, **exception_log_data(cleanup_error)},
                )
                raise RequestLockUnavailable(retry_after_seconds=max(1, math.ceil(ttl_sec))) from e
            raise RequestLockUnavailable from e

    owner_token = _local_acquire(key, ttl_sec)
    if owner_token is None:
        safe_increment("request_dedup", tags=["outcome:duplicate", "backend:local"])
        return None
    safe_increment("request_dedup", tags=["outcome:acquired", "backend:local"])
    return RequestLockLease(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        message_id=message_id,
        owner_token=owner_token,
    )


def _reset_for_testing() -> None:
    """Drop all in-process state. Tests call this between cases."""
    _local.entries.clear()
