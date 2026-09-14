"""Bound concurrent parent wakes without imposing a lifetime messaging quota.

Each agent run owns its turn budget; child messages remain deliverable across
explicit continuations. The semaphore limits concurrently executing wake tasks.
"""

import asyncio
import os

from framework.logging.enhanced_logger import get_logger

logger = get_logger()
DEFAULT_INTERIM_WAKE_CONCURRENCY = 8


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


_interim_wake_semaphore: asyncio.Semaphore | None = None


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


def _reset_for_testing() -> None:
    global _interim_wake_semaphore
    _interim_wake_semaphore = None


__all__ = ["DEFAULT_INTERIM_WAKE_CONCURRENCY", "interim_wake_concurrency", "interim_wake_slot"]
