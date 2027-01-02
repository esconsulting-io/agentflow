"""An agent MCP connection belongs to a user of one identity provider, not to everyone with that user's id.

Two providers sign in a user with the same subject. The OAuth flow, the connections API and PostgreSQL are real; the
providers and the verification of their access tokens (covered by the sign-in tests) are replaced.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import html
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from fastapi import FastAPI
import httpx
import jwt
from pydantic import SecretStr
import pytest
from sqlalchemy import event, text

from agentflow_core.agent_mcp.tokens import pkce_s256_challenge
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import agent_mcp_exposure
from agentflow_core.app.mcp_server import delegation
from agentflow_core.app.mcp_server.oauth import routes, upstream
from agentflow_core.app.mcp_server.oauth.tickets import TRANSACTION_TTL_SECONDS, sign_ticket
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.config.agent_mcp_login import DEPRECATED_LOGIN_SETTINGS, OIDC_LOGIN_SETTINGS, agent_mcp_login_issuer
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import get_async_session, get_database, set_current_tenant, tenant_context
from agentflow_core.database.migration_models import Agent, AgentMcpExposure
from agentflow_core.security.oidc_discovery import OidcDiscoveryCache
from agentflow_core.utils.encryption import get_encryption_service
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

BASE_URL = "https://api.agentflow.test"
SUBJECT = "user-1"
# Public IP literals keep the URL-safety check off DNS.
PROVIDER_A = "https://93.184.215.14/realms/acme"
PROVIDER_B = "https://93.184.215.15/"
AUTH0 = "https://login.agentflow.test/"
VERIFIER = "v" * 64
REDIRECT_URI = "http://localhost:4567/callback"


@dataclass
class Providers:
    """Every identity provider in the test. Each one honours only the refresh tokens it issued itself."""

    tenant: str
    # The ``iss`` of the next access tokens, when it is not the provider that issues them.
    token_issuer: str | None = None
    refresh_tokens: dict[str, str] = field(default_factory=dict)
    access_tokens: dict[str, str] = field(default_factory=dict)
    # (request path, refresh token) of every request that carried a stored sign-in.
    received: list[tuple[str, str]] = field(default_factory=list)

    async def discovery(self, url: str) -> dict[str, Any]:
        issuer = next(item for item in (PROVIDER_A, PROVIDER_B) if url.startswith(item))
        root = issuer.rstrip("/")
        return {
            "issuer": issuer,
            "jwks_uri": f"{root}/certs",
            "authorization_endpoint": f"{root}/authorize",
            "token_endpoint": f"{root}/token",
            "revocation_endpoint": f"{root}/revoke",
        }

    def answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        issuer = next(item for item in (PROVIDER_A, PROVIDER_B, AUTH0) if url.startswith(item))
        if request.headers["content-type"] == "application/json":
            body = request.read().decode()
            presented = next(token for token in self.refresh_tokens if token in body)
        else:
            form = {name: values[0] for name, values in parse_qs(request.content.decode()).items()}
            presented = form.get("refresh_token") or form.get("token")
        if presented is not None:
            self.received.append((url, presented))
            if self.refresh_tokens.pop(presented, None) != issuer:
                return httpx.Response(400, json={"error": "invalid_grant"})
            if url.endswith("/revoke"):
                return httpx.Response(200)
        access_token, refresh_token = f"at-{uuid4()}", f"rt-{uuid4()}"
        self.access_tokens[access_token] = self.token_issuer or issuer
        self.refresh_tokens[refresh_token] = issuer
        return httpx.Response(200, json={"access_token": access_token, "refresh_token": refresh_token})

    async def verify(self, _request: object, token: str, *, purpose: str) -> tuple[str, dict[str, str]]:
        assert purpose == "user"
        return "user", {"iss": self.access_tokens[token], "sub": SUBJECT}

    async def principal(self, claims: dict[str, str], *, raw_token: str, request: object) -> Any:
        del raw_token, request
        set_current_tenant(self.tenant)
        return _principal(issuer=claims["iss"], tenant=self.tenant)


def _principal(*, issuer: str, tenant: str) -> Any:
    return authenticated_principal_fixture(
        identity=PrincipalRef(provider="idp", issuer=issuer, subject=SUBJECT, kind="human"), tenant_name=tenant
    )


@dataclass
class World:
    providers: Providers
    public_id: str
    client: httpx.AsyncClient
    monkeypatch: pytest.MonkeyPatch

    def sign_in_with(self, issuer: str) -> None:
        """Deploy the settings of one identity provider."""
        for name in (*OIDC_LOGIN_SETTINGS, *DEPRECATED_LOGIN_SETTINGS):
            self.monkeypatch.setattr(settings, name, type(settings).model_fields[name].default)
        family = "AGENT_MCP_AUTH0" if issuer == AUTH0 else "AGENT_MCP_OIDC"
        self.monkeypatch.setattr(settings, f"{family}_ISSUER", issuer)
        self.monkeypatch.setattr(settings, f"{family}_CLIENT_ID", "agentflow")
        self.monkeypatch.setattr(settings, f"{family}_CLIENT_SECRET", SecretStr("client-secret"))
        if issuer == AUTH0:
            self.monkeypatch.setattr(settings, "AGENT_MCP_AUTH0_AUDIENCE", "https://api.example.test")

    async def login(self, *, inbox: bool = False) -> tuple[str, httpx.Response]:
        """Sign in at the configured provider and follow its callback."""
        registered = await self.client.post("/oauth/register", json={"redirect_uris": ["http://localhost/callback"]})
        client_id = registered.json()["client_id"]
        started = await self.client.get(
            "/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT_URI,
                "code_challenge": pkce_s256_challenge(VERIFIER),
                "code_challenge_method": "S256",
                "scope": "agentflow:inbox offline_access" if inbox else "agentflow:read offline_access",
                "resource": f"{BASE_URL}/mcp/inbox" if inbox else f"{BASE_URL}/mcp/x/{self.public_id}",
            },
        )
        assert started.status_code == 302
        login = _query(started.headers["location"])
        page = await self.client.get(login["redirect_uri"], params={"code": "login-code", "state": login["state"]})
        return client_id, page

    async def consent_ticket(self, *, inbox: bool = False) -> tuple[str, str]:
        client_id, page = await self.login(inbox=inbox)
        assert page.status_code == 200
        if inbox:
            assert "see, create and answer your decisions" in page.text
            assert "Sales Agent" not in page.text
        match = re.search(r'name="ticket" value="([^"]+)"', page.text)
        assert match is not None, page.text
        return client_id, html.unescape(match.group(1))

    async def approve(self, ticket: str) -> str:
        approved = await self.client.post("/oauth/consent", data={"ticket": ticket, "decision": "approve"})
        return _query(approved.headers["location"])["code"]

    async def exchange(self, client_id: str, code: str) -> httpx.Response:
        return await self.client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": VERIFIER,
            },
        )

    async def connect(self, *, inbox: bool = False) -> Connection:
        """Connect one MCP client through the configured provider."""
        client_id, ticket = await self.consent_ticket(inbox=inbox)
        return await self.redeem(client_id, await self.approve(ticket))

    async def redeem(self, client_id: str, code: str) -> Connection:
        tokens = await self.exchange(client_id, code)
        assert tokens.status_code == 200, tokens.text
        claims = jwt.decode(tokens.json()["access_token"], options={"verify_signature": False})
        return Connection(
            grant_id=claims["mcp_grant_id"], client_id=client_id, refresh_token=tokens.json()["refresh_token"]
        )

    async def refresh(
        self, connection: Connection, *, resource: str | None = None, scope: str | None = None
    ) -> httpx.Response:
        """Present the client's refresh token; the client keeps the replacement when there is one."""
        response = await self.client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": connection.client_id,
                "refresh_token": connection.refresh_token,
                **({"resource": resource} if resource is not None else {}),
                **({"scope": scope} if scope is not None else {}),
            },
        )
        if response.status_code == 200:
            connection.refresh_token = response.json()["refresh_token"]
        return response

    async def listed(self) -> list[str]:
        """The connections shown to the configured provider's user."""
        response = await self.client.get("/agent-mcp-connections")
        assert response.status_code == 200, response.text
        return [item["id"] for item in response.json()]

    async def disconnect(self, connection: Connection) -> int:
        return (await self.client.delete(f"/agent-mcp-connections/{connection.grant_id}")).status_code


@dataclass
class Connection:
    grant_id: str
    client_id: str
    refresh_token: str


def _query(location: str) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(location).query).items()}


@pytest.fixture
async def deployment(disposable_processing_tenant: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    tenant = disposable_processing_tenant
    providers = Providers(tenant=tenant)
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    monkeypatch.setattr(settings, "AGENT_MCP_PUBLIC_BASE_URL", BASE_URL)
    monkeypatch.setattr(settings, "AGENT_MCP_TOKEN_SECRET", SecretStr("s" * 48))
    discovery = OidcDiscoveryCache(fetch=providers.discovery, allow_private_network=lambda: False)
    monkeypatch.setattr(upstream, "oidc_discovery", discovery)
    monkeypatch.setattr(upstream, "upstream_transport", httpx.MockTransport(providers.answer))
    monkeypatch.setattr(upstream, "verify_token_for_request", providers.verify)
    monkeypatch.setattr(upstream, "build_user_principal", providers.principal)

    async def agent_name(_principal: object, _agent_id: str) -> str:
        return "Sales Agent"

    monkeypatch.setattr(routes, "agent_name_if_accessible", agent_name)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(routes.router)
    app.include_router(agent_mcp_exposure.router)
    app.dependency_overrides[get_current_user] = lambda: _principal(
        issuer=agent_mcp_login_issuer(settings) or "", tenant=tenant
    )
    agent_id, public_id = str(uuid4()), "agx_" + uuid4().hex[:22]
    async with tenant_context(tenant), get_async_session() as session, session.begin():
        session.add(Agent(id=agent_id, name=f"Issuer{uuid4().hex}", is_system_agent=False))
        await session.flush()
        session.add(
            AgentMcpExposure(
                agent_id=agent_id,
                public_id=public_id,
                enabled=True,
                enabled_tools=["get_prompt"],
                server_name="issuer",
                created_by_user_id="admin",
                updated_by_user_id="admin",
            )
        )
    transport = httpx.ASGITransport(app=app)
    try:
        async with tenant_context(tenant), httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            yield World(providers=providers, public_id=public_id, client=client, monkeypatch=monkeypatch)
    finally:
        # The module's tests share one database; deleting the agent deletes its connections.
        async with tenant_context(tenant), get_async_session() as session, session.begin():
            await session.execute(
                text("DELETE FROM agent_mcp_grants WHERE resource_kind = 'inbox' AND user_id = :user"),
                {"user": SUBJECT},
            )
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
        get_encryption_service.cache_clear()


async def _row(connection: Connection) -> Any:
    async with get_async_session() as session:
        result = await session.execute(
            text(
                "SELECT login_issuer, revoked_at IS NOT NULL AS revoked, "
                "upstream_refresh_token_encrypted IS NOT NULL AS has_sign_in FROM agent_mcp_grants WHERE id = :id"
            ),
            {"id": connection.grant_id},
        )
        return result.one()


async def _forget_issuer(connection: Connection) -> None:
    """Make the row what a version without ``login_issuer`` stored."""
    async with get_async_session() as session, session.begin():
        await session.execute(
            text("UPDATE agent_mcp_grants SET login_issuer = NULL WHERE id = :id"), {"id": connection.grant_id}
        )


@contextmanager
def _grant_statements(engine: Any) -> Iterator[list[str]]:
    statements: list[str] = []

    def capture(_connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if "agent_mcp_grants" in statement:
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", capture)


@pytest.mark.protected_behavior("agent-mcp-connections-belong-to-one-issuers-user")
async def test_the_same_user_id_at_another_provider_cannot_list_or_revoke_a_connection(deployment: World) -> None:
    deployment.sign_in_with(PROVIDER_A)
    at_a = await deployment.connect()
    deployment.sign_in_with(PROVIDER_B)
    at_b = await deployment.connect()
    # Stored like the issuer of a principal id: the trailing slash does not make another provider.
    assert ((await _row(at_a)).login_issuer, (await _row(at_b)).login_issuer) == (PROVIDER_A, PROVIDER_B.rstrip("/"))
    deployment.providers.received.clear()

    engine = (await get_database()).engine.sync_engine
    with _grant_statements(engine) as list_statements:
        assert await deployment.listed() == [at_b.grant_id]
    with _grant_statements(engine) as revoke_statements:
        assert await deployment.disconnect(at_a) == 404
    assert (len(list_statements), len(revoke_statements)) == (1, 1)
    assert tuple(await _row(at_a)) == (PROVIDER_A, False, True)
    assert deployment.providers.received == []

    deployment.sign_in_with(PROVIDER_A)
    assert await deployment.listed() == [at_a.grant_id]
    assert await deployment.disconnect(at_a) == 204
    assert [url for url, _token in deployment.providers.received] == [f"{PROVIDER_A}/revoke"]
    assert (await _row(at_b)).revoked is False


@pytest.mark.protected_behavior("agent-mcp-refresh-needs-the-connections-own-issuer")
async def test_a_connection_is_not_renewed_at_another_provider_and_survives_until_its_own_is_restored(
    deployment: World,
) -> None:
    deployment.sign_in_with(PROVIDER_A)
    connection = await deployment.connect()
    deployment.providers.received.clear()

    deployment.sign_in_with(PROVIDER_B)
    refused = await deployment.refresh(connection)
    assert (refused.status_code, refused.json()["error"]) == (400, "invalid_grant")
    with pytest.raises(upstream.UpstreamDelegationError) as agent_run:
        await delegation.delegated_user(
            grant_id=connection.grant_id, user_id=SUBJECT, tenant=deployment.providers.tenant
        )
    assert agent_run.value.reconnect is True
    assert deployment.providers.received == []
    assert tuple(await _row(connection)) == (PROVIDER_A, False, True)

    deployment.sign_in_with(PROVIDER_A)
    assert (await deployment.refresh(connection)).status_code == 200


@pytest.mark.protected_behavior("agent-mcp-refresh-replay-revokes-at-any-issuer")
async def test_a_replayed_refresh_token_revokes_the_connection_even_after_a_change_of_provider(
    deployment: World,
) -> None:
    deployment.sign_in_with(PROVIDER_A)
    connection = await deployment.connect()
    stolen = Connection(connection.grant_id, connection.client_id, connection.refresh_token)
    assert (await deployment.refresh(connection)).status_code == 200

    deployment.sign_in_with(PROVIDER_B)
    assert (await deployment.refresh(stolen)).status_code == 400
    assert tuple(await _row(connection)) == (PROVIDER_A, True, False)


async def test_a_code_is_not_exchanged_at_another_provider(deployment: World) -> None:
    deployment.sign_in_with(PROVIDER_A)
    client_id, ticket = await deployment.consent_ticket()
    code = await deployment.approve(ticket)

    deployment.sign_in_with(PROVIDER_B)
    refused = await deployment.exchange(client_id, code)
    assert (refused.status_code, refused.json()["error"]) == (400, "invalid_grant")
    assert deployment.providers.received == []
    async with get_async_session() as session:
        rows = (await session.execute(text("SELECT login_issuer, revoked_at FROM agent_mcp_grants"))).all()
    assert [(row.login_issuer, row.revoked_at is not None) for row in rows] == [(PROVIDER_A, True)]


async def test_a_client_can_always_disconnect_but_only_the_issuing_provider_receives_the_sign_in(
    deployment: World,
) -> None:
    deployment.sign_in_with(PROVIDER_A)
    recorded, unrecorded = await deployment.connect(), await deployment.connect()
    await _forget_issuer(unrecorded)
    deployment.providers.received.clear()

    deployment.sign_in_with(PROVIDER_B)
    for connection in (recorded, unrecorded):
        response = await deployment.client.post(
            "/oauth/revoke", data={"token": connection.refresh_token, "client_id": connection.client_id}
        )
        assert response.status_code == 200
        row = await _row(connection)
        assert (row.revoked, row.has_sign_in) == (True, False)
    assert deployment.providers.received == []


@pytest.mark.protected_behavior("agent-mcp-unrecorded-issuer-is-proven-never-assumed")
async def test_a_connection_without_an_issuer_keeps_working_and_is_listed_once_its_provider_renews_it(
    deployment: World,
) -> None:
    deployment.sign_in_with(PROVIDER_A)
    connection = await deployment.connect()
    await _forget_issuer(connection)

    assert await deployment.listed() == []
    assert await deployment.disconnect(connection) == 404
    assert (await deployment.refresh(connection)).status_code == 200
    assert (await _row(connection)).login_issuer == PROVIDER_A
    assert await deployment.listed() == [connection.grant_id]


async def test_a_connection_without_an_issuer_is_never_recorded_as_a_provider_that_did_not_renew_it(
    deployment: World,
) -> None:
    deployment.sign_in_with(PROVIDER_A)
    connection = await deployment.connect()
    await _forget_issuer(connection)

    deployment.sign_in_with(PROVIDER_B)
    assert await deployment.listed() == []
    refused = await deployment.refresh(connection)
    assert (refused.status_code, refused.json()["error"]) == (400, "invalid_grant")
    assert tuple(await _row(connection)) == (None, True, False)


async def test_a_connection_with_no_issuer_and_no_stored_sign_in_must_reconnect(deployment: World) -> None:
    deployment.sign_in_with(PROVIDER_A)
    connection = await deployment.connect()
    await _forget_issuer(connection)
    async with get_async_session() as session, session.begin():
        await session.execute(
            text("UPDATE agent_mcp_grants SET upstream_refresh_token_encrypted = NULL WHERE id = :id"),
            {"id": connection.grant_id},
        )

    refused = await deployment.refresh(connection)
    assert refused.json() == {"error": "invalid_grant", "error_description": delegation.RECONNECT_MESSAGE}
    assert tuple(await _row(connection)) == (None, True, False)


async def test_a_consent_page_opened_before_an_upgrade_still_connects_and_records_the_issuer(deployment: World) -> None:
    deployment.sign_in_with(PROVIDER_A)
    client_id, ticket = await deployment.consent_ticket()
    claims = jwt.decode(ticket, options={"verify_signature": False})
    assert claims.pop("login_issuer") == PROVIDER_A
    older_ticket = sign_ticket("consent", claims, ttl_seconds=TRANSACTION_TTL_SECONDS)

    tokens = await deployment.exchange(client_id, await deployment.approve(older_ticket))
    assert tokens.status_code == 200
    async with get_async_session() as session:
        assert await session.scalar(text("SELECT login_issuer FROM agent_mcp_grants")) == PROVIDER_A


@pytest.mark.parametrize("token_issuer", [None, "https://tenant.auth0.test/"])
async def test_the_deprecated_auth0_login_keeps_its_connections_whatever_issuer_its_tokens_name(
    deployment: World, token_issuer: str | None
) -> None:
    """Auth0 tokens may name another trusted issuer. Such a connection records none and works as it always has."""
    deployment.sign_in_with(AUTH0)
    deployment.providers.token_issuer = token_issuer
    recorded = AUTH0.rstrip("/") if token_issuer is None else None
    connection = await deployment.connect()
    assert (await _row(connection)).login_issuer == recorded
    for _ in range(2):
        assert (await deployment.refresh(connection)).status_code == 200
        assert (await _row(connection)).login_issuer == recorded
        assert await deployment.listed() == [connection.grant_id]
    deployment.providers.received.clear()

    assert await deployment.disconnect(connection) == 204
    assert [url for url, _token in deployment.providers.received] == [f"{AUTH0}oauth/revoke"]
    assert await deployment.listed() == []


@pytest.mark.protected_behavior("agent-mcp-recorded-issuer-is-never-replaced")
async def test_a_recorded_issuer_is_never_replaced(deployment: World) -> None:
    """Otherwise one token naming another trusted issuer would clear it, and with it the connection's protection."""
    deployment.sign_in_with(AUTH0)
    client_id, ticket = await deployment.consent_ticket()
    code = await deployment.approve(ticket)
    deployment.providers.token_issuer = "https://tenant.auth0.test/"

    connection = await deployment.redeem(client_id, code)
    assert (await _row(connection)).login_issuer == AUTH0.rstrip("/")
    assert (await deployment.refresh(connection)).status_code == 200
    assert (await _row(connection)).login_issuer == AUTH0.rstrip("/")


async def test_inbox_grant_isolated_from_agent_refresh_and_revoked_by_its_owner(deployment: World) -> None:
    deployment.sign_in_with(PROVIDER_A)
    deployment.monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", True)
    inbox_url = f"{BASE_URL}/mcp/inbox"
    agent_url = f"{BASE_URL}/mcp/x/{deployment.public_id}"
    agent = await deployment.connect()
    inbox = await deployment.connect(inbox=True)
    for connection, other in ((agent, inbox_url), (inbox, agent_url)):
        refused = await deployment.refresh(connection, resource=other)
        assert (refused.status_code, refused.json()["error"]) == (400, "invalid_grant")
    for connection, other_scope in ((agent, "agentflow:inbox"), (inbox, "agentflow:mcp")):
        refused = await deployment.refresh(connection, scope=other_scope)
        assert (refused.status_code, refused.json()["error"]) == (400, "invalid_grant")
    renewed = await deployment.refresh(inbox)
    assert renewed.status_code == 200
    assert renewed.json()["scope"] == "agentflow:inbox offline_access"
    assert (await deployment.refresh(agent, resource=agent_url)).status_code == 200

    engine = (await get_database()).engine.sync_engine
    with _grant_statements(engine) as statements:
        listing = await deployment.client.get("/agent-mcp-connections")
    assert len(statements) == 1
    assert listing.status_code == 200
    item, old = listing.json()
    assert (item["id"], item["resource_kind"], item["agent_id"], item["agent_name"]) == (
        inbox.grant_id,
        "inbox",
        None,
        "Decision inbox",
    )
    assert old["id"] == agent.grant_id
    assert "resource_kind" not in old  # Existing strict SDK models reject unknown fields.
    deployment.sign_in_with(PROVIDER_B)
    assert await deployment.listed() == []
    assert await deployment.disconnect(inbox) == 404
    deployment.sign_in_with(PROVIDER_A)
    assert await deployment.disconnect(inbox) == 204
    assert tuple(await _row(inbox)) == (PROVIDER_A, True, False)
    assert (await deployment.refresh(inbox)).status_code == 400
    assert await deployment.listed() == [agent.grant_id]


async def test_disabled_inbox_refuses_pending_consent_and_refresh_even_without_resource(deployment: World) -> None:
    deployment.sign_in_with(PROVIDER_A)
    deployment.monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", True)
    inbox = await deployment.connect(inbox=True)
    client_id, pending = await deployment.consent_ticket(inbox=True)
    code = await deployment.approve(pending)
    _, ticket = await deployment.consent_ticket(inbox=True)
    deployment.monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", False)
    refused = await deployment.client.post("/oauth/consent", data={"ticket": ticket, "decision": "approve"})
    assert refused.status_code == 400
    assert "location" not in refused.headers
    exchange = await deployment.exchange(client_id, code)
    assert (exchange.status_code, exchange.json()["error"]) == (400, "invalid_grant")
    response = await deployment.refresh(inbox)
    assert (response.status_code, response.json()["error"]) == (400, "invalid_grant")
    assert await deployment.listed() == []
    assert (await _row(inbox)).revoked is False


async def test_inbox_mcp_binds_only_its_live_connection_and_never_forwards_credentials(deployment: World) -> None:
    from fastapi.responses import JSONResponse

    from agentflow_core.app.mcp_server import routes as resources
    from agentflow_core.app.mcp_server.inbox import server

    deployment.sign_in_with(PROVIDER_A)
    deployment.monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", True)
    deployment.monkeypatch.setattr(resources, "build_user_principal", deployment.providers.principal)
    inbox = await deployment.connect(inbox=True)
    agent = await deployment.connect()
    inbox_url = f"{BASE_URL}/mcp/inbox"
    agent_url = f"{BASE_URL}/mcp/x/{deployment.public_id}"
    inbox_token = (await deployment.refresh(inbox, resource=inbox_url)).json()["access_token"]
    agent_token = (await deployment.refresh(agent)).json()["access_token"]

    async def capture(scope, receive, send):
        ctx = scope[server.INBOX_MCP_SCOPE_KEY]
        assert (ctx.tenant, ctx.connection_id, ctx.client_id) == (
            deployment.providers.tenant,
            inbox.grant_id,
            inbox.client_id,
        )
        assert ctx.principal.identity.subject == SUBJECT
        assert ctx.principal.raw_token is None
        assert ctx.principal.runtime_budget_context is not None
        assert b"authorization" not in dict(scope["headers"])
        await JSONResponse({"bound": True})(scope, receive, send)

    deployment.monkeypatch.setattr(server.inbox_mcp_session_manager, "handle_request", capture)
    app = FastAPI()
    app.include_router(resources.router)
    app.include_router(routes.router)
    app.include_router(resources.inbox_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as client:
        missing = await client.post(inbox_url)
        assert missing.status_code == 401
        metadata_path = "/.well-known/oauth-protected-resource/mcp/inbox"
        assert f'resource_metadata="{BASE_URL}{metadata_path}"' in missing.headers["www-authenticate"]
        discovery = await client.get(metadata_path)
        assert discovery.json()["resource"] == inbox_url
        assert discovery.json()["scopes_supported"] == ["agentflow:inbox", "offline_access"]
        for url, other in ((inbox_url, agent_token), (agent_url, inbox_token)):
            swapped = await client.post(url, headers={"Authorization": f"Bearer {other}"})
            assert (swapped.status_code, swapped.json()["error"]) == (401, "invalid_token")
        headers = {"Authorization": f"Bearer {inbox_token}"}
        assert (await client.post(inbox_url, headers={**headers, "Origin": "https://evil.test"})).status_code == 403
        engine = (await get_database()).engine.sync_engine
        with _grant_statements(engine) as reads:
            ok = await client.post(inbox_url, headers=headers)
        assert (ok.status_code, ok.json(), len(reads)) == (200, {"bound": True}, 1)
        revoked = await client.post("/oauth/revoke", data={"token": inbox_token, "client_id": inbox.client_id})
        assert revoked.status_code == 200
        denied = await client.post(inbox_url, headers=headers)
        assert (denied.status_code, denied.json()["error"]) == (401, "invalid_token")


@pytest.mark.parametrize("stage", ["login", "exchange", "refresh"])
async def test_inbox_requires_the_configured_issuer_even_under_deprecated_settings(
    deployment: World, stage: str
) -> None:
    deployment.sign_in_with(AUTH0)
    deployment.monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", True)
    other = "https://tenant.auth0.test/"
    if stage == "login":
        deployment.providers.token_issuer = other
        _, response = await deployment.login(inbox=True)
        assert response.status_code == 302
        assert _query(response.headers["location"])["error"] == "access_denied"
    else:
        client_id, ticket = await deployment.consent_ticket(inbox=True)
        code = await deployment.approve(ticket)
        if stage == "exchange":
            deployment.providers.token_issuer = other
            response = await deployment.exchange(client_id, code)
        else:
            inbox = await deployment.redeem(client_id, code)
            deployment.providers.token_issuer = other
            response = await deployment.refresh(inbox)
        assert (response.status_code, response.json()["error"]) == (400, "invalid_grant")
        assert "access_token" not in response.json()
    assert await deployment.listed() == []


async def test_inbox_never_inherits_legacy_ownership_of_unrecorded_issuers(deployment: World) -> None:
    deployment.sign_in_with(AUTH0)
    deployment.monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", True)
    inbox = await deployment.connect(inbox=True)
    await _forget_issuer(inbox)
    assert await deployment.listed() == []
    assert await deployment.disconnect(inbox) == 404
    assert (await deployment.refresh(inbox)).status_code == 400


@pytest.mark.parametrize("kind", ["agent", "legacy-agent", "inbox"])
async def test_concurrent_approval_of_one_consent_ticket_authorizes_only_one_connection(
    deployment: World, kind: str
) -> None:
    deployment.sign_in_with(PROVIDER_A)
    deployment.monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", True)
    client_id, ticket = await deployment.consent_ticket(inbox=kind == "inbox")
    if kind == "legacy-agent":
        claims = jwt.decode(ticket, options={"verify_signature": False})
        claims.pop("grant_id", None)
        ticket = sign_ticket("consent", claims, ttl_seconds=TRANSACTION_TTL_SECONDS)

    # Both requests already have the same binding cookie before either response can delete it.
    requests = [
        deployment.client.build_request("POST", "/oauth/consent", data={"ticket": ticket, "decision": "approve"})
        for _ in range(2)
    ]
    responses = await asyncio.gather(*(deployment.client.send(request) for request in requests))
    assert all(response.status_code == 303 for response in responses)
    replies = [_query(response.headers["location"]) for response in responses]
    assert sorted(reply.get("error", "ok") for reply in replies) == ["access_denied", "ok"]
    (code,) = [reply["code"] for reply in replies if "code" in reply]
    connection = await deployment.redeem(client_id, code)
    assert await deployment.listed() == [connection.grant_id]
    assert (await deployment.refresh(connection)).status_code == 200
