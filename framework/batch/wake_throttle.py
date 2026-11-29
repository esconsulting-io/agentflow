"""Throttling for interim child->parent wakes.

A running non-blocking sub-agent wakes its parent with an interim message
(``tools/internal/message_parent.py`` ->
``framework/services/child_message_wake_jobs.py::wake_parent_with_child_message``), each running a
full parent root turn in a detached task. Two limits keep that fan-out bounded:

* **Concurrency.** Without a ceiling, N concurrent children each spawn an
  unbounded parent-wake turn. :func:`interim_wake_slot` is a single process-wide
  semaphore (:data:`DEFAULT_INTERIM_WAKE_CONCURRENCY`, env-overridable). A wake
  takes a slot without waiting, and only once its root turn is admitted; a full
  semaphore or a busy root turn defers the durable wake job, so one chat's
  queued wakes never hold a permit while another turn owns that chat. It does
  NOT gate sub-agent completion follow-ups, which are bounded by the batch
  worker pool.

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


def interim_wake_slot() -> asyncio.Semaphore:
    """The process-wide semaphore bounding concurrent interim parent-wake turns.

    Taken without waiting by an admitted wake turn only — never on the child's
    calling path, and never while waiting for the conversation's root turn.
    """
    global _interim_wake_semaphore
    if _interim_wake_semaphore is None:
        _interim_wake_semaphore = asyncio.Semaphore(interim_wake_concurrency())
    return _interim_wake_semaphore


def _conversation_wake_key(tenant_id: str, conversation_id: str, chain_id: str | None = None) -> str:
    key = f"agentflow_conversation_wake_budget:{redis_key_segment(tenant_id)}:{conversation_id}"
    return key if chain_id is None else f"{key}:chain:{redis_key_segment(chain_id)}"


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


async def increment_conversation_wake_count(
    *, tenant_id: str, conversation_id: str, chain_id: str | None = None
) -> int:
    """Atomically bump the per-conversation aggregate wake counter and return the new total.

    Bounds total interim child->parent wakes on one conversation regardless of how
    many distinct children exist. Uses the shared Redis ``INCR`` (with an
    ``EXPIRE`` so the key doesn't live forever) when available so the count is
    correct across workers, falling back to an LRU-bounded process-local counter
    otherwise. Chat-addressed updates supply their causal chain so independent
    schedule/event activations do not consume each other's loop budget.
    """
    key = _conversation_wake_key(tenant_id, conversation_id, chain_id)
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


async def decrement_conversation_wake_count(
    *, tenant_id: str, conversation_id: str, chain_id: str | None = None
) -> None:
    """Return one reserved wake that was rejected or never published."""
    key = _conversation_wake_key(tenant_id, conversation_id, chain_id)
    redis_client = await get_shared_redis()
    if redis_client is not None:
        try:
            await redis_client.decr(key)
        except Exception as exc:  # noqa: BLE001 — mirror increment: fall back to the local counter
            logger.warning(f"Conversation wake-budget decr failed ({key}), using local counter: {exc}")
        else:
            return
    if key in _local_wake_counts:
        _local_wake_counts[key] = max(0, _local_wake_counts[key] - 1)


def _reset_for_testing() -> None:
    """Drop the interim-wake semaphore + local counter state. Tests call this between cases."""
    global _interim_wake_semaphore
    _interim_wake_semaphore = None
    _local_wake_counts.clear()


__all__ = [
    "DEFAULT_CONVERSATION_WAKE_BUDGET",
    "DEFAULT_INTERIM_WAKE_CONCURRENCY",
    "conversation_wake_budget",
    "decrement_conversation_wake_count",
    "increment_conversation_wake_count",
    "interim_wake_concurrency",
    "interim_wake_slot",
]
