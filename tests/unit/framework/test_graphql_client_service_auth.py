"""Auth-path tests for tenant-scoped service principals (background/scheduled jobs).

Service principals authenticate via ``INTERNAL_API_TOKEN`` + ``snc-tenant`` and
send ``snc-userid=system@syncly.us`` so Core API mutations that require an audit
actor have an explicit subject. Human internal-proxy calls still send the
delegated human id.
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
    SERVICE_PRINCIPAL_CORE_API_ACTOR_ID,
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
async def test_service_principal_sends_system_actor_userid(monkeypatch):
    """Prod (LLM Obs account_summary): omitting snc-userid made Core persist fail
    after LLM with "User ID is required to persist generated account fields."
    """
    monkeypatch.setenv("INTERNAL_API_TOKEN", "svc-internal-token")
    set_tenant_context("acme")
    set_auth_principal(build_service_principal(tenant_id="acme"))

    captured: dict = {}
    client = _new_client(_capture_handler(captured))
    await client.execute("Op", "query { ok }", idempotent=True)

    headers = captured["headers"]
    assert headers["authorization"] == "Bearer svc-internal-token"
    assert headers["snc-tenant"] == "acme"
    assert headers["snc-userid"] == SERVICE_PRINCIPAL_CORE_API_ACTOR_ID


@pytest.mark.asyncio
async def test_service_principal_works_with_prefer_internal_auth(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "svc-internal-token")
    set_tenant_context("acme")
    set_auth_principal(build_service_principal(tenant_id="acme"))

    captured: dict = {}
    client = _new_client(_capture_handler(captured))
    await client.execute("Op", "query { ok }", idempotent=True, prefer_internal_auth=True)

    headers = captured["headers"]
    assert headers["authorization"] == "Bearer svc-internal-token"
    assert headers["snc-tenant"] == "acme"
    assert headers["snc-userid"] == SERVICE_PRINCIPAL_CORE_API_ACTOR_ID


@pytest.mark.asyncio
async def test_user_principal_still_sends_delegated_human_userid(monkeypatch):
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
    monkeypatch.setattr(
        "framework.services.graphql_client.get_internal_api_token",
        lambda: "",
    )
    set_tenant_context("acme")
    set_auth_principal(build_service_principal(tenant_id="acme"))

    client = _new_client(_capture_handler({}))
    with pytest.raises(Exception, match="INTERNAL_API_TOKEN"):
        await client.execute("Op", "query { ok }", idempotent=True)
