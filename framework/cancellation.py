"""
Central Cancellation Manager

Provides simple cooperative cancellation for agent executions.
Uses asyncio.Event as cancellation tokens for safe, cooperative cancellation.
"""

import asyncio

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Global registry of active calls and their cancellation tokens
ACTIVE_CALLS: dict[str, asyncio.Event] = {}
_ACTIVE_CALLS_LOCK = asyncio.Lock()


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
        ACTIVE_CALLS[call_id] = cancellation_token
    logger.debug(f"Registered active call: {call_id}")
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
            logger.debug(f"Deregistered active call: {call_id}")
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
        token = ACTIVE_CALLS.get(call_id)
    if token is not None:
        token.set()
        logger.info(f"Cancellation requested for call: {call_id}")
        return True
    logger.warning(f"Attempted to cancel unknown call: {call_id}")
    return False


async def cancel_all_calls() -> list[str]:
    """
    Request cancellation of all active calls.

    Returns:
        List of call_ids that were cancelled
    """
    async with _ACTIVE_CALLS_LOCK:
        items = list(ACTIVE_CALLS.items())
    cancelled_calls = [call_id for call_id, _ in items]
    for call_id, token in items:
        token.set()
        logger.info(f"Cancellation requested for call: {call_id}")

    if cancelled_calls:
        logger.info(f"Requested cancellation for {len(cancelled_calls)} active calls")
    else:
        logger.info("No active calls to cancel")

    return cancelled_calls


def get_active_calls() -> list[str]:
    """
    Get list of currently active call IDs.

    Returns:
        List of active call_ids
    """
    return list(ACTIVE_CALLS.keys())


def is_call_cancelled(call_id: str) -> bool:
    """
    Check if a call has been cancelled.

    Args:
        call_id: Unique identifier for the execution

    Returns:
        True if call is cancelled, False otherwise
    """
    if call_id in ACTIVE_CALLS:
        return ACTIVE_CALLS[call_id].is_set()
    return False
