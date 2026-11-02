"""Throttling for interim child->parent wakes.

A running non-blocking sub-agent wakes its parent with an interim message
(``tools/internal/message_parent.py`` ->
``framework/batch/processor.py::wake_parent_with_child_message``), each running a
full parent root turn in a detached task. Two limits keep that fan-out bounded:

* **Concurrency.** Without a ceiling, N concurrent children each spawn an
  unbounded parent-wake turn. :func:`interim_wake_slot` is a single process-wide
  semaphore (:data:`DEFAULT_INTERIM_WAKE_CONCURRENCY`, env-overridable) acquired
  *inside* the detached wake task, after a weakly retained process-local
  tenant/conversation admission lock (:func:`interim_wake_conversation_slot`).
  One chat's queued wakes therefore occupy at most one global permit while they
  wait for the conversation's root-turn lease, which stays the cross-process
  authority. The child returns without blocking on either, so
  the channel's deadlock-freedom is preserved while concurrent parent-wake turns
  stay capped. It does NOT gate sub-agent completion follow-ups, which run inline
  bounded only by the batch worker pool.

* **Per-conversation aggregate budget.** The per-child budget bounds one child,
  but a woken parent can dispatch more children that each wake again, so total
  interim fan-out per conversation is unbounded without a conversation-wide cap.
  :func:`increment_conversation_wake_count` bumps a shared counter (Redis when
  available, LRU-bounded process-local fallback otherwise).
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import os
from weakref import WeakValueDictionary

from framework.logging.enhanced_logger import get_logger
from framework.utils.redis_pool import get_shared_redis, redis_key_segment

logger = get_logger()

DEFAULT_INTERIM_WAKE_CONCURRENCY = 8

# Per-conversation aggregate ceiling on interim child->parent wakes. Sits well
# above the per-child budget so a single chatty child never starves siblings,
# while still capping a runaway parent<->children loop.
DEFAULT_CONVERSATION_WAKE_BUDGET = 60

# TTL on the aggregate wake counter so keys don't accumulate forever. Mirrors the
# follow-up mutex TTL ceiling: above the longest turn a conversation's interim
# wakes can span, bounded so a stale key eventually expires and a later
# conversation reusing the id starts fresh.
_WAKE_COUNT_TTL_SECONDS = 960

_MAX_LOCAL_WAKE_COUNTS = 10_000


def _positive_int_env(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        logger.warning(f"Ignoring invalid integer value for {name}: {value!r}")
        return default
    return max(1, parsed)


def interim_wake_concurrency() -> int:
    return _positive_int_env("INTERIM_WAKE_CONCURRENCY", DEFAULT_INTERIM_WAKE_CONCURRENCY)


def conversation_wake_budget() -> int:
    return _positive_int_env("CONVERSATION_WAKE_BUDGET", DEFAULT_CONVERSATION_WAKE_BUDGET)


_interim_wake_semaphore: asyncio.Semaphore | None = None
_interim_conversation_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()


def interim_wake_conversation_slot(*, tenant_id: str | None, conversation_id: str) -> asyncio.Lock:
    """Serialize same-chat interim admission locally; the root-turn lease still owns the conversation."""
    if not tenant_id or not conversation_id:
        raise ValueError("Interim wake admission requires a tenant and conversation")
    key = (tenant_id, conversation_id)
    lock = _interim_conversation_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _interim_conversation_locks[key] = lock
    return lock


def interim_wake_slot() -> asyncio.Semaphore:
    """The process-wide semaphore bounding concurrent interim parent-wake turns.

    Acquire it with ``async with`` *inside* the detached wake task, around the
    parent turn only — never on the child's calling path, so the child never
    blocks on a saturated cap.
    """
    global _interim_wake_semaphore
    if _interim_wake_semaphore is None:
        _interim_wake_semaphore = asyncio.Semaphore(interim_wake_concurrency())
    return _interim_wake_semaphore


def _conversation_wake_key(tenant_id: str | None, conversation_id: str) -> str:
    return f"agentflow_conversation_wake_budget:{redis_key_segment(tenant_id)}:{conversation_id}"


# Process-local fallback counters keyed by the same composite key as the Redis
# counter — correct for a single worker, best-effort across workers. LRU-bounded so a long-lived
# process can't accumulate one counter per conversation forever.
_local_wake_counts: OrderedDict[str, int] = OrderedDict()


def _bump_local_wake_count(key: str) -> int:
    total = _local_wake_counts.pop(key, 0) + 1
    _local_wake_counts[key] = total
    while len(_local_wake_counts) > _MAX_LOCAL_WAKE_COUNTS:
        _local_wake_counts.popitem(last=False)
    return total


async def increment_conversation_wake_count(*, tenant_id: str | None, conversation_id: str) -> int:
    """Atomically bump the per-conversation aggregate wake counter and return the new total.

    Bounds total interim child->parent wakes on one conversation regardless of how
    many distinct children exist. Uses the shared Redis ``INCR`` (with an
    ``EXPIRE`` so the key doesn't live forever) when available so the count is
    correct across workers, falling back to an LRU-bounded process-local counter
    otherwise.
    """
    key = _conversation_wake_key(tenant_id, conversation_id)
    redis_client = await get_shared_redis()
    if redis_client is not None:
        try:
            total = await redis_client.incr(key)
            await redis_client.expire(key, _WAKE_COUNT_TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fall back to the local counter
            logger.warning(f"Conversation wake-budget incr failed ({key}), using local counter: {exc}")
        else:
            return int(total)
    return _bump_local_wake_count(key)


def _reset_for_testing() -> None:
    """Drop the interim-wake semaphore + local counter state. Tests call this between cases."""
    global _interim_wake_semaphore
    _interim_wake_semaphore = None
    _local_wake_counts.clear()


__all__ = [
    "DEFAULT_CONVERSATION_WAKE_BUDGET",
    "DEFAULT_INTERIM_WAKE_CONCURRENCY",
    "conversation_wake_budget",
    "increment_conversation_wake_count",
    "interim_wake_concurrency",
    "interim_wake_conversation_slot",
    "interim_wake_slot",
]
