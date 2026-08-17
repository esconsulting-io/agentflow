"""Per-conversation serialization mutex for root-agent turns.

Background sub-agent completions push a follow-up root-agent turn onto the
parent conversation (``framework/services/root_agent_follow_up_service.py``). When two
background children of the same conversation finish near-simultaneously, two
follow-up turns would otherwise call ``Agent.run`` at root scope concurrently —
each reserves a seq block and rebuilds/appends root history independently,
interleaving the timeline. The ``/chat`` request lock is keyed on
``(tenant, conversation, message)`` and only dedups duplicate client
submissions; it is not a per-conversation mutex and the follow-up path bypasses
it entirely.

This helper gives the follow-up path a real, blocking, per-conversation mutex:
concurrent follow-ups on one conversation run one at a time, while different
conversations proceed in parallel.

Design
------
Reuses the shared Redis client and the ``SET NX PX`` + compare-and-delete
release idiom already used by ``request_dedup`` and ``mcp/token_refresh``. The
acquire is *blocking* (polls until the holder releases or the deadline elapses),
not a try-and-reject — follow-ups must serialize and each still run its own
turn, so a contended caller waits rather than being dropped.

Every held key carries a TTL so a crashed holder cannot deadlock the
conversation: a waiter acquires once the dead holder's key expires. Release is a
compare-and-delete so a caller only ever drops its own key, never a later
holder's.

When Redis is unavailable, falls back to a process-local ``asyncio.Lock`` keyed
on the conversation — correct for a single worker, best-effort across workers.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
import contextlib
import time
from typing import Any
import uuid

from framework.logging.enhanced_logger import get_logger
from framework.utils.redis_pool import get_shared_redis, redis_key_segment

logger = get_logger()

# The held-lock TTL must exceed the longest turn a holder can legitimately run
# while holding it, or the key expires mid-turn and a queued follow-up proceeds
# concurrently — exactly the interleave this mutex exists to prevent. The
# background job/turn ceiling is BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS (900s) and
# a live /chat root turn can run at least as long, so the TTL sits above that
# ceiling with margin. It stays bounded so a crashed holder still expires and a
# waiter eventually proceeds (crash recovery is the TTL, not forever).
_DEFAULT_TTL_SECONDS = 960.0
_DEFAULT_WAIT_SECONDS = 960.0
_POLL_INTERVAL_SECONDS = 0.1
_MAX_LOCAL_LOCKS = 10_000

# Process-local fallback locks keyed on the conversation key. LRU-bounded so a
# long-lived process can't accumulate one lock per conversation forever.
_local_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()


def _build_key(tenant_id: str | None, conversation_id: str) -> str:
    """Compose a Redis key that isolates the mutex by (tenant, conversation)."""
    tenant = redis_key_segment(tenant_id)
    return f"agentflow_conversation_follow_up_lock:{tenant}:{conversation_id}"


def _get_local_lock(key: str) -> asyncio.Lock:
    lock = _local_locks.get(key)
    if lock is not None:
        _local_locks.move_to_end(key)
        return lock
    while len(_local_locks) >= _MAX_LOCAL_LOCKS:
        _local_locks.popitem(last=False)
    lock = asyncio.Lock()
    _local_locks[key] = lock
    return lock


async def _release_redis(redis_client: Any, key: str, owner_token: str) -> None:
    """Compare-and-delete release so we only ever drop our own key."""
    try:
        await redis_client.eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
            1,
            key,
            owner_token,
        )
    except Exception as exc:  # noqa: BLE001 — release is best-effort; TTL covers a missed delete
        logger.debug(f"Conversation follow-up lock release failed ({key}): {exc}")


@contextlib.asynccontextmanager
async def serialize_conversation_follow_up(
    *,
    tenant_id: str | None,
    conversation_id: str,
    ttl_seconds: float = _DEFAULT_TTL_SECONDS,
    wait_seconds: float = _DEFAULT_WAIT_SECONDS,
) -> AsyncIterator[None]:
    """Serialize root-agent follow-up turns for one conversation.

    Blocks until the per-conversation mutex is acquired, runs the wrapped body,
    then releases in a ``finally``. Concurrent callers on the same conversation
    run one at a time; different conversations are independent.

    The Redis key carries ``ttl_seconds`` so a crashed holder cannot deadlock
    the conversation. ``wait_seconds`` bounds how long a contended caller waits
    before proceeding anyway (rather than blocking forever); the bound is large
    enough to cover a normal follow-up turn and matches the holder TTL so a
    waiter that gives up does so only after the holder's key would have expired.
    """
    if not conversation_id:
        yield
        return

    key = _build_key(tenant_id, conversation_id)
    redis_client = await get_shared_redis()

    if redis_client is not None:
        owner_token = uuid.uuid4().hex
        ttl_ms = max(1, int(round(ttl_seconds * 1000)))
        deadline = time.monotonic() + wait_seconds
        acquired = False
        redis_failed = False
        while True:
            try:
                acquired = bool(await redis_client.set(key, owner_token, px=ttl_ms, nx=True))
            except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fall back to local lock
                logger.warning(f"Conversation follow-up lock acquire failed ({key}), using local lock: {exc}")
                redis_failed = True
                break
            if acquired:
                break
            if time.monotonic() >= deadline:
                logger.warning(f"Conversation follow-up lock wait timed out ({key}); proceeding without the lock held.")
                break
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)

        if not redis_failed:
            try:
                yield
            finally:
                if acquired:
                    await _release_redis(redis_client, key, owner_token)
            return

    lock = _get_local_lock(key)
    async with lock:
        yield


def _reset_for_testing() -> None:
    """Drop process-local fallback state. Tests call this between cases."""
    _local_locks.clear()


__all__ = ["serialize_conversation_follow_up"]
