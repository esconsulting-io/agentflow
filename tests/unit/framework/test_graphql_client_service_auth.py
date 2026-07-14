"""Auth-path tests for tenant-scoped service principals (background/scheduled jobs).

A service principal has no delegated user, so it must authenticate to the API via
internal-proxy service auth (``INTERNAL_API_TOKEN`` + ``snc-tenant``) and send NO
``snc-userid`` header — while the existing user-delegated path is unchanged.
"""

from __future__ import annotations

import httpx
import pytest

from framework.context.tool_context import (
    build_internal_proxy_principal,
    build_service_principal,
    clear_context,
    set_auth_principal,
    set_tenant_context,
)
from framework.identity.principal import canonical_principal_id
from framework.services.graphql_client import (
    _CONNECT_TIMEOUT,
    _MAX_CONNECTIONS,
    _MAX_KEEPALIVE_CONNECTIONS,
    _POOL_TIMEOUT,
    _READ_TIMEOUT,
    _WRITE_TIMEOUT,
    GraphQLClient,
    GraphQLProfile,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _new_client(handler) -> GraphQLClient:
    client = GraphQLClient.__new__(GraphQLClient)
    # A distinct profile token proves the service path uses INTERNAL_API_TOKEN, not this.
    client._profiles = {"default": GraphQLProfile(base_url="https://gql.test/graphql", bearer_token="profile-token")}
    client._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(connect=_CONNECT_TIMEOUT, read=_READ_TIMEOUT, write=_WRITE_TIMEOUT, pool=_POOL_TIMEOUT),
        limits=httpx.Limits(max_connections=_MAX_CONNECTIONS, max_keepalive_connections=_MAX_KEEPALIVE_CONNECTIONS),
    )
    return client


def _capture_handler(captured: dict) -> object:
    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        return httpx.Response(200, request=request, json={"data": {"ok": True}})

    return handler


@pytest.fixture(autouse=True)
def _clean_context():
    clear_context()
    yield
    clear_context()


@pytest.mark.asyncio
async def test_service_principal_sends_tenant_header_without_userid(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "svc-internal-token")
    set_tenant_context("acme")
    set_auth_principal(build_service_principal(tenant_id="acme"))

    captured: dict = {}
    client = _new_client(_capture_handler(captured))
    await client.execute("Op", "query { ok }", idempotent=True)

    headers = captured["headers"]
    assert headers["authorization"] == "Bearer svc-internal-token"
    assert headers["snc-tenant"] == "acme"
    assert "snc-userid" not in headers


@pytest.mark.asyncio
async def test_service_principal_works_with_prefer_internal_auth(monkeypatch):
    """``account_recommendations`` passes ``prefer_internal_auth=True``; a service
    principal must satisfy it (no user context) rather than raising."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "svc-internal-token")
    set_tenant_context("acme")
    set_auth_principal(build_service_principal(tenant_id="acme"))

    captured: dict = {}
    client = _new_client(_capture_handler(captured))
    await client.execute("Op", "query { ok }", idempotent=True, prefer_internal_auth=True)

    headers = captured["headers"]
    assert headers["authorization"] == "Bearer svc-internal-token"
    assert headers["snc-tenant"] == "acme"
    assert "snc-userid" not in headers


@pytest.mark.asyncio
async def test_user_principal_still_sends_both_headers(monkeypatch):
    """Regression: a real user internal-proxy call is unchanged — tenant AND userid."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "svc-internal-token")
    user_id = canonical_principal_id(provider="auth0", issuer="https://login.test", subject="u-1", kind="human")
    set_tenant_context("acme")
    set_auth_principal(build_internal_proxy_principal(tenant_id="acme", user_id=user_id))

    captured: dict = {}
    client = _new_client(_capture_handler(captured))
    await client.execute("Op", "query { ok }", idempotent=True)

    headers = captured["headers"]
    assert headers["authorization"] == "Bearer svc-internal-token"
    assert headers["snc-tenant"] == "acme"
    assert headers["snc-userid"] == user_id


@pytest.mark.asyncio
async def test_service_principal_requires_internal_token(monkeypatch):
    """With no INTERNAL_API_TOKEN, a service principal fails loudly rather than
    silently falling back to the profile bearer token."""
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    set_tenant_context("acme")
    set_auth_principal(build_service_principal(tenant_id="acme"))

    client = _new_client(_capture_handler({}))
    with pytest.raises(Exception, match="INTERNAL_API_TOKEN"):
        await client.execute("Op", "query { ok }", idempotent=True)
