"""Request-lock seam for endpoint tests that stub ``try_acquire_request_lock``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

from agentflow_core.execution.request_lock import RequestLockLease
from tests.fixtures.redis_scripts import RegisteredScriptRedis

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


_LOCK_KEY_PREFIX = "agentflow_request_lock:"


class _ReleaseRecordingRedis(RegisteredScriptRedis):
    """Redis stand-in that answers only the release compare-and-delete, reporting each to ``release``."""

    def __init__(self, release: Callable[..., Awaitable[Any]]) -> None:
        self._release = release

    async def eval(self, _script: str, _numkeys: int, key: str, owner_token: str) -> int:
        tenant_id, identity = key.removeprefix(_LOCK_KEY_PREFIX).split(":", 1)
        conversation_id, message_id = identity.rsplit(":", 1)
        await self._release(tenant_id, conversation_id, message_id, owner_token=owner_token)
        return 1


def record_request_lock_releases(monkeypatch: Any, release: Callable[..., Awaitable[Any]]) -> None:
    """Fake the request lock's Redis so each lease release reports ``(tenant_id, conversation_id, message_id,
    owner_token=)`` to ``release``. Pair with a stubbed acquire such as :func:`grant_request_lock`."""
    monkeypatch.setattr(
        "agentflow_core.execution.request_lock.get_shared_redis",
        AsyncMock(return_value=_ReleaseRecordingRedis(release)),
    )
