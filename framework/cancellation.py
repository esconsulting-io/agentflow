"""
Central Cancellation Manager

Provides simple cooperative cancellation for agent executions.
Uses asyncio.Event as cancellation tokens for safe, cooperative cancellation.
"""

import asyncio
import time

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Global registry of active calls: maps call_id → (cancellation_event, registration_timestamp)
ACTIVE_CALLS: dict[str, tuple[asyncio.Event, float]] = {}
_ACTIVE_CALLS_LOCK = asyncio.Lock()

DEFAULT_STALE_CALL_MAX_AGE_SECONDS = 3600


class OperationCancelled(Exception):
    """Exception raised when an operation is cancelled by user request."""

    def __init__(self, call_id: str):
        self.call_id = call_id
        super().__init__(f"Operation {call_id} was cancelled")


async def register_call(call_id: str) -> asyncio.Event:
    """
    Register a new active call and return its cancellation token.

    Args:
        call_id: Unique identifier for the execution

    Returns:
        asyncio.Event that will be set when cancellation is requested
    """
    cancellation_token = asyncio.Event()
    async with _ACTIVE_CALLS_LOCK:
        ACTIVE_CALLS[call_id] = (cancellation_token, time.monotonic())
    logger.debug("Registered active call: %s", call_id)
    return cancellation_token


async def deregister_call(call_id: str) -> bool:
    """
    Remove a call from the active registry.

    Args:
        call_id: Unique identifier for the execution

    Returns:
        True if call was found and removed, False otherwise
    """
    async with _ACTIVE_CALLS_LOCK:
        if call_id in ACTIVE_CALLS:
            del ACTIVE_CALLS[call_id]
            logger.debug("Deregistered active call: %s", call_id)
            return True
        return False


async def cancel_call(call_id: str) -> bool:
    """
    Request cancellation of an active call.

    Args:
        call_id: Unique identifier for the execution to cancel

    Returns:
        True if call was found and cancellation requested, False otherwise
    """
    async with _ACTIVE_CALLS_LOCK:
        entry = ACTIVE_CALLS.get(call_id)
        if entry is not None:
            entry[0].set()
    if entry is not None:
        logger.info("Cancellation requested for call: %s", call_id)
        return True
    logger.warning("Attempted to cancel unknown call: %s", call_id)
    return False


async def cancel_all_calls() -> list[str]:
    """
    Request cancellation of all active calls.

    Returns:
        List of call_ids that were cancelled
    """
    async with _ACTIVE_CALLS_LOCK:
        items = list(ACTIVE_CALLS.items())
        for _call_id, (token, _) in items:
            token.set()
    cancelled_calls = [call_id for call_id, _ in items]
    for call_id in cancelled_calls:
        logger.info("Cancellation requested for call: %s", call_id)

    if cancelled_calls:
        logger.info("Requested cancellation for %d active calls", len(cancelled_calls))
    else:
        logger.info("No active calls to cancel")

    return cancelled_calls


async def get_active_calls() -> list[str]:
    """
    Get list of currently active call IDs.

    Returns:
        List of active call_ids
    """
    async with _ACTIVE_CALLS_LOCK:
        return list(ACTIVE_CALLS.keys())


async def is_call_active(call_id: str) -> bool:
    """Check if a call is registered (under lock)."""
    async with _ACTIVE_CALLS_LOCK:
        return call_id in ACTIVE_CALLS


async def is_call_cancelled(call_id: str) -> bool:
    """
    Check if a call has been cancelled.

    Args:
        call_id: Unique identifier for the execution

    Returns:
        True if call is cancelled, False otherwise
    """
    async with _ACTIVE_CALLS_LOCK:
        entry = ACTIVE_CALLS.get(call_id)
    if entry is not None:
        token, _ = entry
        return token.is_set()
    return False


async def cleanup_stale_calls(max_age_seconds: int = DEFAULT_STALE_CALL_MAX_AGE_SECONDS) -> list[str]:
    """
    Remove entries from ACTIVE_CALLS that have been registered longer than max_age_seconds.

    Returns:
        List of call_ids that were cleaned up
    """
    now = time.monotonic()
    stale_ids: list[str] = []
    async with _ACTIVE_CALLS_LOCK:
        for call_id, (token, registered_at) in list(ACTIVE_CALLS.items()):
            if now - registered_at > max_age_seconds:
                stale_ids.append(call_id)
                # Set the token so any coroutine awaiting it can wake up and exit
                token.set()
                del ACTIVE_CALLS[call_id]
    if stale_ids:
        logger.info("Cleaned up %d stale ACTIVE_CALLS entries: %s", len(stale_ids), stale_ids)
    return stale_ids
