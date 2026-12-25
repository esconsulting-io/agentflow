"""An auth-path outage is a retryable 503; a real rejection keeps its 401/403 (rulebook ERR-5)."""

import asyncpg.exceptions
import httpx
import jwt
import pytest
import redis.exceptions
from sqlalchemy import exc as sqlalchemy_exc

from agentflow_core.app.auth_failures import auth_rejection, is_infrastructure_failure
from agentflow_core.plugins.contracts import PluginProviderUnavailableError

_OUTAGES = [
    PluginProviderUnavailableError("tenant mapping offline"),
    ConnectionError("refused"),
    TimeoutError("timed out"),
    jwt.PyJWKClientConnectionError("JWKS unreachable"),
    httpx.ConnectError("idp unreachable"),
    redis.exceptions.ConnectionError("redis down"),
    sqlalchemy_exc.OperationalError("SELECT 1", {}, Exception("server closed the connection")),
    sqlalchemy_exc.InterfaceError("SELECT 1", {}, Exception("connection is closed")),
    asyncpg.exceptions.CannotConnectNowError("the database system is starting up"),
]
_REJECTIONS = [
    ValueError("HQ does not belong to product"),
    PermissionError("denied"),
    RuntimeError("principal is not allowed"),
    jwt.InvalidTokenError("bad signature"),
    LookupError("no such tenant"),
]


@pytest.mark.parametrize("exc", _OUTAGES, ids=lambda exc: type(exc).__name__)
def test_an_outage_is_a_503_with_the_same_detail(exc):
    error = auth_rejection(exc, status_code=403, detail="Admin tenant mapping could not be verified.")
    assert (error.status_code, error.detail) == (503, "Admin tenant mapping could not be verified.")


@pytest.mark.parametrize("exc", _REJECTIONS, ids=lambda exc: type(exc).__name__)
@pytest.mark.parametrize("status_code", [401, 403])
def test_a_real_rejection_keeps_its_status(exc, status_code):
    error = auth_rejection(exc, status_code=status_code, detail="Runtime authentication failed.")
    assert (error.status_code, error.detail) == (status_code, "Runtime authentication failed.")


def test_an_outage_wrapped_with_raise_from_is_still_an_outage():
    try:
        try:
            raise ConnectionError("db down")
        except ConnectionError as cause:
            raise RuntimeError("tenant lookup failed") from cause
    except RuntimeError as exc:
        assert is_infrastructure_failure(exc)


def test_a_rejection_raised_while_handling_an_unrelated_outage_stays_a_rejection():
    try:
        try:
            raise ConnectionError("cache miss path failed")
        except ConnectionError:
            raise PermissionError("denied")  # noqa: B904 — the implicit context is what this test is about
    except PermissionError as exc:
        assert exc.__context__ is not None
        assert not is_infrastructure_failure(exc)
