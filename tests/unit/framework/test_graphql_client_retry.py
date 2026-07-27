"""Regression tests for graphql_client retry / timeout hardening."""

from __future__ import annotations

import asyncio
import os

import httpx
import pytest

from framework.exceptions import ToolError
from framework.services.graphql_client import (
    _CONNECT_TIMEOUT,
    _MAX_CONNECTIONS,
    _MAX_KEEPALIVE_CONNECTIONS,
    _POOL_TIMEOUT,
    _READ_TIMEOUT,
    _RETRY_MAX_ATTEMPTS,
    _WRITE_TIMEOUT,
    GraphQLClient,
    GraphQLClientError,
    GraphQLProfile,
    is_graphql_service_unavailable_error,
)

pytestmark = [pytest.mark.unit, pytest.mark.regression]


def test_graphql_missing_profile_is_typed_as_service_unavailable() -> None:
    client = GraphQLClient.__new__(GraphQLClient)
    client._profiles = {}

    with pytest.raises(ToolError) as exc_info:
        client._get_profile("default")

    assert exc_info.value.error_type == "GRAPHQL_PROFILE_NOT_CONFIGURED"
    assert is_graphql_service_unavailable_error(exc_info.value) is True


def test_graphql_schema_error_is_not_typed_as_service_unavailable() -> None:
    error = ToolError(
        "Cannot query field searchSynclyEmails",
        tool_name="graphql_client",
        error_type="GRAPHQL_ERRORS",
    )

    assert is_graphql_service_unavailable_error(error) is False


def test_graphql_http_validation_error_is_not_typed_as_service_unavailable() -> None:
    error = ToolError(
        "GraphQL request failed: 400",
        tool_name="graphql_client",
        details={"http_status": 400},
        error_type="GRAPHQL_HTTP_ERROR",
    )

    assert is_graphql_service_unavailable_error(error) is False


def test_graphql_statusless_http_error_is_not_typed_as_service_unavailable() -> None:
    error = ToolError(
        "GraphQL response decoding failed",
        tool_name="graphql_client",
        error_type="GRAPHQL_HTTP_ERROR",
    )

    assert is_graphql_service_unavailable_error(error) is False


def test_graphql_http_error_rejects_malformed_status_diagnostic() -> None:
    error = ToolError(
        "GraphQL request failed",
        tool_name="graphql_client",
        details={"http_status": "503"},
        error_type="GRAPHQL_HTTP_ERROR",
    )

    assert is_graphql_service_unavailable_error(error) is False


def _new_client(handler, *, base_url: str = "https://gql.test/graphql") -> GraphQLClient:
    """Build a GraphQLClient whose ``_http_client`` dispatches into ``handler``.

    Sidesteps env-driven profile loading so the test owns the wire surface.
    """
    client = GraphQLClient.__new__(GraphQLClient)
    client._profiles = {"default": GraphQLProfile(base_url=base_url, bearer_token="test-token")}
    client._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(
            connect=_CONNECT_TIMEOUT,
            read=_READ_TIMEOUT,
            write=_WRITE_TIMEOUT,
            pool=_POOL_TIMEOUT,
        ),
        limits=httpx.Limits(
            max_connections=_MAX_CONNECTIONS,
            max_keepalive_connections=_MAX_KEEPALIVE_CONNECTIONS,
        ),
    )
    return client


@pytest.fixture(autouse=True)
def _patch_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Capture asyncio.sleep durations and skip real waits."""
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("asyncio.sleep", fake_sleep)
    return sleeps


@pytest.mark.asyncio
async def test_timeout_is_configured_on_http_client(monkeypatch: pytest.MonkeyPatch):
    """Construction should set the documented connect/read/write/pool timeouts on the shared client."""
    # Stop dotenv from clobbering the env we set below.
    monkeypatch.setattr("framework.services.graphql_client.load_dotenv", lambda **_: None)
    monkeypatch.setenv("GRAPHQL_DEFAULT_URL", "https://gql.test/graphql")
    monkeypatch.setenv("GRAPHQL_DEFAULT_BEARER_TOKEN", "test-token")

    client = GraphQLClient()
    try:
        timeout = client._http_client.timeout
        assert timeout.connect == _CONNECT_TIMEOUT
        assert timeout.read == _READ_TIMEOUT
        assert timeout.write == _WRITE_TIMEOUT
        assert timeout.pool == _POOL_TIMEOUT
    finally:
        await client._http_client.aclose()


@pytest.mark.asyncio
async def test_per_request_timeout_only_overrides_read(_patch_sleep: list[float]):
    """A scalar ``timeout=`` on ``execute`` must NOT collapse all per-component timeouts.

    httpx replaces every component (connect, read, write, pool) with a single
    scalar at request time, so we send a per-component ``httpx.Timeout`` whose
    connect/write/pool stay at the documented constants and whose read reflects
    the caller-supplied per-request budget.
    """
    captured: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["timeout"] = request.extensions.get("timeout") or {}
        return httpx.Response(200, request=request, json={"data": {"ok": True}})

    client = _new_client(handler)
    try:
        await client.execute("PingQuery", "query { ping }", timeout=120.0, idempotent=True)
    finally:
        await client._http_client.aclose()

    timeouts = captured["timeout"]
    assert timeouts["read"] == 120.0
    assert timeouts["connect"] == _CONNECT_TIMEOUT
    assert timeouts["write"] == _WRITE_TIMEOUT
    assert timeouts["pool"] == _POOL_TIMEOUT


@pytest.mark.asyncio
async def test_succeeds_after_one_503_retry(_patch_sleep: list[float]):
    """A single 503 should be retried; the second 200 should be returned to the caller."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, request=request, json={"detail": "warming up"})
        return httpx.Response(200, request=request, json={"data": {"ping": "pong"}})

    client = _new_client(handler)
    try:
        result = await client.execute("PingQuery", "query { ping }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert result == {"ping": "pong"}
    assert calls == 2
    # One backoff between the failed and successful attempt.
    assert len(_patch_sleep) == 1
    assert _patch_sleep[0] >= 0


@pytest.mark.asyncio
async def test_retry_after_header_is_honored(_patch_sleep: list[float]):
    """A 429 with ``Retry-After`` should drive the wait verbatim (capped at the backoff ceiling)."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                request=request,
                headers={"Retry-After": "2.5"},
                json={"detail": "slow down"},
            )
        return httpx.Response(200, request=request, json={"data": {"ok": True}})

    client = _new_client(handler)
    try:
        result = await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert result == {"ok": True}
    assert calls == 2
    assert _patch_sleep == [2.5]


@pytest.mark.asyncio
async def test_retry_exhaustion_raises_typed_error(_patch_sleep: list[float]):
    """After ``_RETRY_MAX_ATTEMPTS`` retryable responses, surface ``GraphQLClientError``."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, request=request, json={"detail": "still down"})

    client = _new_client(handler)
    try:
        with pytest.raises(GraphQLClientError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    err = excinfo.value
    assert err.attempts == _RETRY_MAX_ATTEMPTS
    assert err.last_status == 503
    assert calls == _RETRY_MAX_ATTEMPTS
    assert err.error_type == "GRAPHQL_RETRY_EXHAUSTED"
    # Two backoffs between three attempts.
    assert len(_patch_sleep) == _RETRY_MAX_ATTEMPTS - 1


@pytest.mark.asyncio
async def test_retry_exhausted_429_stays_retry_exhausted(_patch_sleep: list[float]):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, request=request, json={"detail": "slow down"})

    client = _new_client(handler)
    try:
        with pytest.raises(GraphQLClientError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    err = excinfo.value
    assert err.last_status == 429
    assert err.error_type == "GRAPHQL_RETRY_EXHAUSTED"
    assert err.is_retryable is True
    assert calls == _RETRY_MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_max_attempts_one_disables_retry_for_retryable_status(_patch_sleep: list[float]):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, request=request, json={"detail": "still down"})

    client = _new_client(handler)
    try:
        with pytest.raises(GraphQLClientError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True, max_attempts=1)
    finally:
        await client._http_client.aclose()

    assert calls == 1
    assert excinfo.value.attempts == 1
    assert excinfo.value.last_status == 503
    assert _patch_sleep == []


@pytest.mark.asyncio
@pytest.mark.parametrize("max_attempts", [True, 0, -1, 1.5, "1"])
async def test_execute_rejects_invalid_max_attempts(max_attempts):
    client = _new_client(lambda request: httpx.Response(200, request=request, json={"data": {"ok": True}}))
    try:
        with pytest.raises(ValueError, match="max_attempts"):
            await client.execute("Op", "query { ok }", idempotent=True, max_attempts=max_attempts)
    finally:
        await client._http_client.aclose()


@pytest.mark.asyncio
async def test_retry_exhaustion_redacts_response_body(_patch_sleep: list[float]):
    secret = "Bearer secret-token-value"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            request=request,
            json={"error": f"temporarily unavailable: {secret}", "api_key": "plaintext-secret"},
        )

    client = _new_client(handler)
    try:
        with pytest.raises(GraphQLClientError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    details_text = str(excinfo.value.details)
    assert "secret-token-value" not in details_text
    assert "plaintext-secret" not in details_text
    assert "[REDACTED]" in details_text


@pytest.mark.asyncio
async def test_transport_errors_are_retried_then_wrapped(_patch_sleep: list[float]):
    """Repeated ``TransportError`` should retry up to the budget, then surface ``GraphQLClientError``."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("dial failure", request=request)

    client = _new_client(handler)
    try:
        with pytest.raises(GraphQLClientError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert calls == _RETRY_MAX_ATTEMPTS
    assert excinfo.value.attempts == _RETRY_MAX_ATTEMPTS
    assert isinstance(excinfo.value.__cause__, httpx.TransportError)


@pytest.mark.asyncio
async def test_non_idempotent_read_timeout_is_not_retried(_patch_sleep: list[float]):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("response timeout after upstream commit", request=request)

    client = _new_client(handler)
    try:
        with pytest.raises(ToolError) as excinfo:
            await client.execute(
                "NewTask",
                "mutation NewTask($input: NewTaskInput!) { newTask(input: $input) { task { uuid } } }",
                {"input": {"name": "Follow up"}},
                idempotent=False,
            )
    finally:
        await client._http_client.aclose()

    assert calls == 1
    assert not isinstance(excinfo.value, GraphQLClientError)
    assert excinfo.value.error_type == "GRAPHQL_TRANSPORT_ERROR"
    assert is_graphql_service_unavailable_error(excinfo.value) is True
    assert _patch_sleep == []


@pytest.mark.asyncio
async def test_non_idempotent_connect_error_is_retried_then_wrapped(_patch_sleep: list[float]):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("dial failure before request send", request=request)

    client = _new_client(handler)
    try:
        with pytest.raises(GraphQLClientError):
            await client.execute("NewTask", "mutation NewTask { newTask { task { uuid } } }", idempotent=False)
    finally:
        await client._http_client.aclose()

    assert calls == _RETRY_MAX_ATTEMPTS
    assert len(_patch_sleep) == _RETRY_MAX_ATTEMPTS - 1


@pytest.mark.asyncio
async def test_non_retryable_4xx_is_not_retried(_patch_sleep: list[float]):
    """A 401 must surface immediately (existing auth-error semantics) — no retry."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, request=request, json={"detail": "expired"})

    client = _new_client(handler)
    try:
        with pytest.raises(ToolError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert calls == 1
    # Must NOT be the retry-exhaustion type — preserve the existing GRAPHQL_HTTP_ERROR.
    assert not isinstance(excinfo.value, GraphQLClientError)
    assert excinfo.value.error_type == "GRAPHQL_HTTP_ERROR"
    assert _patch_sleep == []


@pytest.mark.asyncio
async def test_non_retryable_httpx_error_is_not_labeled_retry_exhausted(_patch_sleep: list[float]):
    """``httpx.HTTPError`` subclasses that bypass tenacity (e.g. ``DecodingError``)
    were never retried — they must NOT surface as ``GRAPHQL_RETRY_EXHAUSTED``
    since consumers match on that to detect retry-budget failures.

    ``DecodingError`` extends ``HTTPError`` but NOT ``TransportError``, so
    tenacity's ``retry_if_exception_type(TransportError)`` predicate skips
    it; the outer ``except httpx.HTTPError`` block in ``graphql_client``
    is the only thing that wraps it.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.DecodingError("body decode failed", request=request)

    client = _new_client(handler)
    try:
        with pytest.raises(ToolError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert not isinstance(excinfo.value, GraphQLClientError)
    assert excinfo.value.error_type == "GRAPHQL_HTTP_ERROR"
    assert is_graphql_service_unavailable_error(excinfo.value) is False
    assert _patch_sleep == []  # never retried


@pytest.mark.asyncio
async def test_invalid_url_is_typed_as_configuration_unavailable(_patch_sleep: list[float]):
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.InvalidURL("invalid GraphQL URL")

    client = _new_client(handler)
    try:
        with pytest.raises(ToolError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert excinfo.value.error_type == "GRAPHQL_CONFIGURATION_ERROR"
    assert is_graphql_service_unavailable_error(excinfo.value) is True
    assert _patch_sleep == []


@pytest.mark.asyncio
async def test_400_validation_error_is_not_retried(_patch_sleep: list[float]):
    """A 400 should surface as a non-retryable ToolError, not GraphQLClientError."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            400,
            request=request,
            json={"errors": [{"message": "Variable $id is required"}]},
        )

    client = _new_client(handler)
    try:
        with pytest.raises(ToolError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert calls == 1
    assert not isinstance(excinfo.value, GraphQLClientError)
    assert _patch_sleep == []


@pytest.mark.asyncio
async def test_http_graphql_error_details_are_redacted(_patch_sleep: list[float]):
    secret = "Bearer secret-token-value"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            request=request,
            json={
                "errors": [
                    {
                        "message": f"authorization: {secret}",
                        "extensions": {"api_key": "plaintext-secret"},
                    }
                ]
            },
        )

    client = _new_client(handler)
    try:
        with pytest.raises(ToolError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    details_text = str(excinfo.value.details)
    assert "secret-token-value" not in excinfo.value.message
    assert "secret-token-value" not in details_text
    assert "plaintext-secret" not in details_text
    assert "[REDACTED]" in details_text
    assert _patch_sleep == []


@pytest.mark.asyncio
async def test_200_graphql_error_details_are_redacted(_patch_sleep: list[float]):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "errors": [
                    {
                        "message": "failed with authorization: Bearer secret-token-value",
                        "extensions": {"api_key": "plaintext-secret"},
                    }
                ]
            },
        )

    client = _new_client(handler)
    try:
        with pytest.raises(ToolError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    details_text = str(excinfo.value.details)
    assert "secret-token-value" not in excinfo.value.message
    assert "secret-token-value" not in details_text
    assert "plaintext-secret" not in details_text
    assert "[REDACTED]" in details_text
    assert _patch_sleep == []


@pytest.mark.asyncio
async def test_200_graphql_error_handles_unexpected_error_shape(_patch_sleep: list[float]):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={"errors": {"message": "unexpected object shape", "token": "secret-token-value"}},
        )

    client = _new_client(handler)
    try:
        with pytest.raises(ToolError) as excinfo:
            await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert excinfo.value.error_type == "GRAPHQL_ERRORS"
    assert "Unknown" in excinfo.value.message
    assert "secret-token-value" not in str(excinfo.value.details)
    assert _patch_sleep == []


@pytest.mark.asyncio
async def test_504_gateway_timeout_retries():
    """504 should be in the retryable set."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < _RETRY_MAX_ATTEMPTS:
            return httpx.Response(504, request=request, json={"detail": "upstream slow"})
        return httpx.Response(200, request=request, json={"data": {"ok": True}})

    client = _new_client(handler)
    try:
        result = await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert result == {"ok": True}
    assert calls == _RETRY_MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_response_with_data_envelope_is_unwrapped(_patch_sleep: list[float]):
    """A standard ``{"data": {...}}`` response should be unwrapped and returned."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={"data": {"thing": {"id": "abc", "name": "ok"}}},
        )

    client = _new_client(handler)
    try:
        result = await client.execute("Op", "query { thing { id name } }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert result == {"thing": {"id": "abc", "name": "ok"}}


@pytest.mark.asyncio
async def test_response_without_data_envelope_raises_malformed(_patch_sleep: list[float]):
    """A response missing the ``data`` envelope must raise ``GRAPHQL_MALFORMED_RESPONSE``.

    Callers depend on always receiving the inner ``data`` dict; a malformed
    response surfaces as a typed ``ToolError`` so they can react, rather than
    a silently-degraded result they would have to defensively re-shape.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={"thing": {"id": "abc"}},  # missing top-level "data" envelope
        )

    client = _new_client(handler)
    try:
        with pytest.raises(ToolError) as excinfo:
            await client.execute("Op", "query { thing { id } }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert excinfo.value.error_type == "GRAPHQL_MALFORMED_RESPONSE"
    assert "missing 'data' envelope" in excinfo.value.message
    assert excinfo.value.details["operation"] == "Op"
    assert _patch_sleep == []  # not a retryable case


@pytest.mark.asyncio
async def test_prefer_internal_auth_requires_tenant_user_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """Internal proxy auth must fail closed instead of falling back to a profile bearer token."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, request=request, json={"data": {"ok": True}})

    monkeypatch.setattr("framework.context.tool_context.get_tenant_id", lambda: None)
    monkeypatch.setattr("framework.context.tool_context.get_user_id", lambda: None)
    monkeypatch.setattr("framework.context.tool_context.get_bearer_token", lambda: "stale-context-token")

    client = _new_client(handler)
    try:
        with pytest.raises(ToolError) as excinfo:
            await client.execute(
                "InternalOp",
                "mutation InternalOp { internalOp { ok } }",
                idempotent=False,
                prefer_internal_auth=True,
            )
    finally:
        await client._http_client.aclose()

    assert excinfo.value.error_type == "GRAPHQL_AUTH_ERROR"
    assert "tenant and user context" in excinfo.value.message
    assert requests == []


@pytest.mark.asyncio
async def test_context_lookup_errors_fall_back_to_profile_token(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["authorization"] = request.headers["Authorization"]
        return httpx.Response(200, request=request, json={"data": {"ok": True}})

    monkeypatch.setattr("framework.services.graphql_client.get_tenant_id", lambda: (_ for _ in ()).throw(LookupError))
    monkeypatch.setattr("framework.services.graphql_client.get_user_id", lambda: "unused-user")
    monkeypatch.setattr("framework.services.graphql_client.get_bearer_token", lambda: "unused-context-token")

    client = _new_client(handler)
    try:
        result = await client.execute("Op", "query { ok }", idempotent=True)
    finally:
        await client._http_client.aclose()

    assert result == {"ok": True}
    assert captured["authorization"] == "Bearer test-token"


@pytest.fixture
def _isolated_graphql_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate profile loading from ``.env`` and ambient GRAPHQL_* env vars."""
    monkeypatch.setattr("framework.services.graphql_client.load_dotenv", lambda **_: None)
    for key in list(os.environ):
        if key.startswith("GRAPHQL_") or key in {"TASKS_GRAPHQL_URL", "BEARER_TOKEN"}:
            monkeypatch.delenv(key, raising=False)


def test_default_profile_survives_without_static_token(monkeypatch: pytest.MonkeyPatch, _isolated_graphql_env: None):
    """``GRAPHQL_DEFAULT_URL`` with no static bearer token keeps ``default`` usable.

    The token may arrive at request time via context/proxy auth, so the named
    profile pass must not re-derive ``default`` and drop the env-loaded profile.
    """
    monkeypatch.setenv("GRAPHQL_DEFAULT_URL", "https://gql.test/graphql")

    client = GraphQLClient()
    try:
        prof = client._get_profile("default")
        assert prof.base_url == "https://gql.test/graphql"
        assert prof.bearer_token == ""
    finally:
        asyncio.run(client._http_client.aclose())


def test_named_profile_does_not_override_default(monkeypatch: pytest.MonkeyPatch, _isolated_graphql_env: None):
    """A real named profile loads alongside the default without disturbing it."""
    monkeypatch.setenv("GRAPHQL_DEFAULT_URL", "https://default.test/graphql")
    monkeypatch.setenv("GRAPHQL_REPORTS_URL", "https://reports.test/graphql")
    monkeypatch.setenv("GRAPHQL_REPORTS_BEARER_TOKEN", "reports-token")

    client = GraphQLClient()
    try:
        default_prof = client._get_profile("default")
        assert default_prof.base_url == "https://default.test/graphql"
        assert default_prof.bearer_token == ""

        reports_prof = client._get_profile("reports")
        assert reports_prof.base_url == "https://reports.test/graphql"
        assert reports_prof.bearer_token == "reports-token"
    finally:
        asyncio.run(client._http_client.aclose())
