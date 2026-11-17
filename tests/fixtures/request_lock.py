"""Request-lock seam for endpoint tests that stub ``try_acquire_request_lock``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from framework.execution.request_lock import RequestLockLease

TEST_LOCK_OWNER = "test-lock-owner"


async def grant_request_lock(
    *,
    tenant_id: str,
    conversation_id: str,
    message_id: str,
    ttl_sec: float = 30,  # noqa: ARG001
) -> RequestLockLease:
    """Grant the requested lock immediately, as an uncontended acquire does."""
    return RequestLockLease(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        message_id=message_id,
        owner_token=TEST_LOCK_OWNER,
    )


def request_lock_outcomes(*outcomes: bool | BaseException) -> Callable[..., Awaitable[RequestLockLease | None]]:
    """Stub acquire answering one outcome per call: True grants, False refuses, an exception raises."""
    pending = iter(outcomes)

    async def _acquire(**kwargs: Any) -> RequestLockLease | None:
        outcome = next(pending)
        if isinstance(outcome, BaseException):
            raise outcome
        return await grant_request_lock(**kwargs) if outcome else None

    return _acquire
