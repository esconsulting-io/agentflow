"""Tell an infrastructure outage on the auth path apart from a credential the caller got wrong (rulebook ERR-5).

A dependency that cannot answer (a provider marked unavailable, a database or cache that cannot be reached, an
identity provider that times out) is a 503: the client should retry. Only a real rejection is a 401/403, because a
401 makes clients drop their session and re-authenticate, so an outage reported as one looks like a logout.
"""

from __future__ import annotations

import asyncpg.exceptions
import httpx
import jwt
import redis.exceptions
from sqlalchemy import exc as sqlalchemy_exc

from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.plugins.contracts import PluginProviderUnavailableError

_INFRASTRUCTURE_FAILURES: tuple[type[BaseException], ...] = (
    PluginProviderUnavailableError,
    ConnectionError,
    TimeoutError,
    jwt.PyJWKClientConnectionError,
    httpx.TransportError,
    redis.exceptions.ConnectionError,
    redis.exceptions.TimeoutError,
    sqlalchemy_exc.OperationalError,
    sqlalchemy_exc.InterfaceError,
    sqlalchemy_exc.DisconnectionError,
    sqlalchemy_exc.TimeoutError,
    asyncpg.exceptions.PostgresConnectionError,
    asyncpg.exceptions.CannotConnectNowError,
    asyncpg.exceptions.TooManyConnectionsError,
)


def is_infrastructure_failure(exc: BaseException) -> bool:
    """Whether ``exc``, or an exception it was explicitly raised from, means a dependency could not answer.

    Only ``__cause__`` (``raise ... from``) is followed: an implicit ``__context__`` would turn a real rejection raised
    while some unrelated error was being handled into an outage.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, _INFRASTRUCTURE_FAILURES):
            return True
        seen.add(id(current))
        current = current.__cause__
    return False


def auth_rejection(exc: BaseException, *, status_code: int, detail: str) -> ApiError:
    """The error for an auth check that failed with ``exc``: 503 for an outage, ``status_code`` otherwise.

    The detail stays the same either way, so the status and code tell the two apart.
    """
    if is_infrastructure_failure(exc):
        return ApiError(503, ErrorCode.AUTH_DEPENDENCY_UNAVAILABLE, detail)
    return ApiError(status_code, ErrorCode.AUTH_CHECK_REJECTED, detail)
