"""
Central Cancellation Manager

Provides simple cooperative cancellation for agent executions.
Uses asyncio.Event as cancellation tokens for safe, cooperative cancellation.

Ownership: each registered call records the tenant and user that started it.
Callers of cancel/list pass their own tenant+user and the registry filters to
only those calls the caller actually owns. A caller passing (None, None)
acts as an admin wildcard — intended for internal paths like SSE disconnect
that cancel their own stream without re-resolving the owner.
"""

import asyncio
from dataclasses import dataclass
import time

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class _ActiveCall:
    token: asyncio.Event
    registered_at: float
    tenant: str | None
    user_id: str | None


# Global registry of active calls: call_id → _ActiveCall
ACTIVE_CALLS: dict[str, _ActiveCall] = {}
_ACTIVE_CALLS_LOCK = asyncio.Lock()

DEFAULT_STALE_CALL_MAX_AGE_SECONDS = 3600


class OperationCancelled(Exception):
    """Exception raised when an operation is cancelled by user request."""

    def __init__(self, call_id: str):
        self.call_id = call_id
        super().__init__(f"Operation {call_id} was cancelled")


def _current_owner() -> tuple[str | None, str | None]:
    """Best-effort capture of (tenant, user) from the current request context.

    Returns `(None, None)` if the ContextVars aren't set — e.g. background
    workers running outside any request. Callers that need the owner must
    pass it explicitly.
    """
    from framework.context.tool_context import get_tenant_id, get_user_id

    return get_tenant_id(), get_user_id()


def _matches_owner(
    active: _ActiveCall,
    tenant: str | None,
    user_id: str | None,
) -> bool:
    """True if the caller's (tenant, user) is allowed to act on this call.

    Asymmetric: if the caller passes a concrete tenant/user, the active call
    must have MATCHING values. A call registered without owner info (None)
    can only be cancelled in admin mode (caller passes None/None); we
    deliberately refuse to let a concrete-identity caller cancel an unowned
    call so any user can't cancel a script-/worker-spawned background job.

    Caller-side None is a wildcard (admin/internal use), e.g. SSE disconnect
    cancelling its own stream without re-resolving the owner.
    """
    if tenant is not None and active.tenant != tenant:
        return False
    return not (user_id is not None and active.user_id != user_id)


async def register_call(
    call_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> asyncio.Event:
    """Register a new active call and return its cancellation token.

    The owning (tenant, user_id) is recorded at registration. Each field is
    auto-captured from the current request ContextVars independently if the
    caller didn't pass it — so `register_call(cid, tenant=t)` still picks up
    the caller's user identity, and vice versa.
    """
    cancellation_token = asyncio.Event()
    if tenant is None or user_id is None:
        ctx_tenant, ctx_user = _current_owner()
        if tenant is None:
            tenant = ctx_tenant
        if user_id is None:
            user_id = ctx_user
    async with _ACTIVE_CALLS_LOCK:
        if call_id in ACTIVE_CALLS:
            raise ValueError(f"Call already registered: {call_id}")
        ACTIVE_CALLS[call_id] = _ActiveCall(
            token=cancellation_token,
            registered_at=time.monotonic(),
            tenant=tenant,
            user_id=user_id,
        )
    logger.debug(f"Registered active call: {call_id}")
    return cancellation_token


async def deregister_call(call_id: str) -> bool:
    """Remove a call from the active registry."""
    async with _ACTIVE_CALLS_LOCK:
        if call_id in ACTIVE_CALLS:
            del ACTIVE_CALLS[call_id]
            logger.debug(f"Deregistered active call: {call_id}")
            return True
        return False


async def cancel_call(
    call_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> bool:
    """Request cancellation of an active call.

    If `tenant` or `user_id` are provided, the call is only cancelled when the
    owner recorded at registration matches. Callers acting on behalf of a user
    MUST pass both so they can't cancel calls belonging to others.
    """
    async with _ACTIVE_CALLS_LOCK:
        active = ACTIVE_CALLS.get(call_id)
        if active is None:
            logger.warning(f"Attempted to cancel unknown call: {call_id}")
            return False
        if not _matches_owner(active, tenant, user_id):
            logger.warning(f"Cancellation of {call_id} denied for non-owner")
            return False
        # Flip the token under the lock so a concurrent deregister/register
        # can't swap ACTIVE_CALLS[call_id] between the ownership check and set().
        active.token.set()
    logger.info(f"Cancellation requested for call: {call_id}")
    return True


async def cancel_all_calls(
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> list[str]:
    """Request cancellation of all calls matching `tenant`/`user_id`.

    Passing both None cancels every active call (admin use only).
    """
    async with _ACTIVE_CALLS_LOCK:
        items = [(cid, active) for cid, active in ACTIVE_CALLS.items() if _matches_owner(active, tenant, user_id)]
        for _, active in items:
            active.token.set()
    cancelled_calls = [cid for cid, _ in items]
    for call_id in cancelled_calls:
        logger.info(f"Cancellation requested for call: {call_id}")

    if cancelled_calls:
        logger.info(f"Requested cancellation for {len(cancelled_calls)} active calls")
    else:
        logger.info("No matching active calls to cancel")

    return cancelled_calls


async def get_active_calls(
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> list[str]:
    """Return the call IDs the caller is allowed to see."""
    async with _ACTIVE_CALLS_LOCK:
        return [cid for cid, active in ACTIVE_CALLS.items() if _matches_owner(active, tenant, user_id)]


async def is_call_active(call_id: str) -> bool:
    """Check if a call is registered (under lock)."""
    async with _ACTIVE_CALLS_LOCK:
        return call_id in ACTIVE_CALLS


async def is_call_cancelled(call_id: str) -> bool:
    """Check if a call has been cancelled."""
    async with _ACTIVE_CALLS_LOCK:
        active = ACTIVE_CALLS.get(call_id)
    return active is not None and active.token.is_set()


async def cleanup_stale_calls(max_age_seconds: int = DEFAULT_STALE_CALL_MAX_AGE_SECONDS) -> list[str]:
    """Remove entries from ACTIVE_CALLS older than `max_age_seconds`."""
    now = time.monotonic()
    stale_ids: list[str] = []
    async with _ACTIVE_CALLS_LOCK:
        for call_id, active in list(ACTIVE_CALLS.items()):
            if now - active.registered_at > max_age_seconds:
                stale_ids.append(call_id)
                # Wake any awaiting coroutine so it can exit.
                active.token.set()
                del ACTIVE_CALLS[call_id]
    if stale_ids:
        logger.info(f"Cleaned up {len(stale_ids)} stale ACTIVE_CALLS entries: {stale_ids}")
    return stale_ids
