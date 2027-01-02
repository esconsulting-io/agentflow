"""HTTP contract of the agent MCP authorization server: the full browser flow plus its CSRF / redirect guards.

Ownership boundaries replaced here: the identity provider (``identity_provider``), upstream token verification
(``resolve_upstream_user``), the exposure/agent lookups, and grant persistence (an in-memory store with the same
contract; the persistence decisions themselves are covered in ``test_agent_mcp_oauth_grants.py``).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
import html
import logging
import re
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
import httpx
import pytest

from agentflow_core.agent_mcp.grant_service import AgentMcpGrant, GrantAuthority, GrantRejected
from agentflow_core.agent_mcp.tokens import new_opaque_token, pkce_s256_challenge, verify_access_token
from agentflow_core.app.mcp_server.oauth import clients, routes
from agentflow_core.app.mcp_server.oauth.upstream import UpstreamLoginError, UpstreamUser
from agentflow_core.config.settings import settings
from tests.unit.app.mcp_server.agent_mcp_oauth_support import (
    AUTH0_CALLBACK,
    AUTH0_ISSUER,
    BASE_URL,
    CLAUDE_CALLBACK,
    OIDC_AUTHORIZE_URL,
    OIDC_CALLBACK,
    OIDC_ISSUER,
    OIDC_TOKEN_URL,
    OTHER_PUBLIC_ID,
    PUBLIC_ID,
    RESOURCE,
    TENANT,
    IdentityProvider,
)

VERIFIER = "x" * 64
LOOPBACK_REDIRECT = "http://localhost:4567/callback"
CLAUDE_CLIENT_ID = "https://claude.ai/oauth/mcp-oauth-client-metadata"
CURSOR_NATIVE = "cursor://anysphere.cursor-mcp/oauth/callback"
CURSOR_WEB = "https://www.cursor.com/agents/mcp/oauth/callback"


@dataclass
class _Store:
    """In-memory stand-in for grant persistence, keyed by token hashes exactly like the real table."""

    by_code: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_refresh: dict[str, AgentMcpGrant] = field(default_factory=dict)
    created: int = 0

    async def create_grant_with_code(self, **kwargs: Any) -> str | None:
        self.created += 1
        self.by_code[kwargs["code_hash"]] = kwargs
        return f"grant-{self.created}"

    async def redeem_authorization_code(self, **kwargs: Any) -> AgentMcpGrant:
        record = self.by_code.pop(kwargs["code_hash"], None)
        if record is None or record["code_challenge"] != pkce_s256_challenge(kwargs["code_verifier"]):
            raise GrantRejected("rejected")
        if (record["client_id"], record["redirect_uri"]) != (kwargs["client_id"], kwargs["redirect_uri"]):
            raise GrantRejected("rejected")
        now = datetime.now(UTC)
        grant = AgentMcpGrant(
            id=f"grant-{self.created}",
            resource_kind="agent",
            agent_id=record["agent_id"],
            public_id=record["public_id"],
            user_id=record["user_id"],
            login_issuer=record["login_issuer"],
            user_email=record["user_email"],
            user_name=record["user_name"],
            user_permissions=record["user_permissions"],
            client_id=record["client_id"],
            client_name=record["client_name"],
            redirect_uri=record["redirect_uri"],
            scope=record["scope"],
            refresh_expires_at=now + timedelta(hours=1),
            created_at=now,
            last_used_at=now,
            revoked_at=None,
        )
        authority = await kwargs["authorize"](grant, None)
        grant = replace(grant, user_permissions=authority.permissions)
        self.by_refresh[kwargs["refresh_token_hash"]] = grant
        return grant

    async def rotate_refresh_token(self, **kwargs: Any) -> AgentMcpGrant:
        grant = self.by_refresh.pop(kwargs["refresh_token_hash"], None)
        if grant is None or grant.client_id != kwargs["client_id"]:
            raise GrantRejected("rejected")
        authority = await kwargs["authorize"](grant, None)
        grant = replace(grant, user_permissions=authority.permissions)
        self.by_refresh[kwargs["new_refresh_token_hash"]] = grant
        return grant


@dataclass
class _World:
    store: _Store
    agent_accessible: bool = True
    enabled_tools: tuple[str, ...] = ("get_prompt",)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    state = _World(store=_Store())

    async def resolve_user(config: Any, tokens: Any) -> UpstreamUser:
        assert tokens.access_token == "upstream-access-token"
        return UpstreamUser(
            principal=SimpleNamespace(),
            subject="idp-user-1",
            login_issuer=config.upstream.recorded_issuer,
            tenant=TENANT,
            email="user@acme.test",
            name="User One",
            permissions=("agents:read",),
        )

    async def exposure_by_public_id(public_id: str) -> Any:
        return (
            SimpleNamespace(agent_id="agent-1", public_id=public_id, enabled_tools=state.enabled_tools)
            if public_id == PUBLIC_ID
            else None
        )

    async def agent_name(principal: Any, agent_id: str) -> str | None:
        return "Sales Agent" if state.agent_accessible and agent_id == "agent-1" else None

    async def current_permissions(grant, _session, *, config, tenant):
        assert tenant == TENANT
        return GrantAuthority(permissions=("agents:read",), login_issuer=grant.login_issuer)

    monkeypatch.setattr(routes, "current_grant_permissions", current_permissions)
    monkeypatch.setattr(routes, "resolve_upstream_user", resolve_user)
    monkeypatch.setattr(routes, "get_enabled_exposure_by_public_id", exposure_by_public_id)
    monkeypatch.setattr(routes, "agent_name_if_accessible", agent_name)
    monkeypatch.setattr(routes, "create_grant_with_code", state.store.create_grant_with_code)
    monkeypatch.setattr(routes, "redeem_authorization_code", state.store.redeem_authorization_code)
    monkeypatch.setattr(routes, "rotate_refresh_token", state.store.rotate_refresh_token)
    return state


def _browser() -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(routes.router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


@pytest.fixture
def cimd_document(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    document = {
        "client_id": CLAUDE_CLIENT_ID,
        "client_name": "Claude",
        "redirect_uris": [CLAUDE_CALLBACK],
        "token_endpoint_auth_method": "none",
    }

    async def resolve_host(_hostname: str) -> list[str]:
        return ["160.79.104.10"]

    monkeypatch.setattr(clients, "resolve_host", resolve_host)
    monkeypatch.setattr(
        clients, "cimd_transport", httpx.MockTransport(lambda _request: httpx.Response(200, json=document))
    )
    return document


async def _register(browser: httpx.AsyncClient) -> str:
    response = await browser.post(
        "/oauth/register", json={"client_name": "Test Client", "redirect_uris": ["http://localhost/callback"]}
    )
    assert response.status_code == 201
    return response.json()["client_id"]


def _authorize_params(client_id: str, **overrides: str | None) -> dict[str, str]:
    params: dict[str, str | None] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": LOOPBACK_REDIRECT,
        "state": "client-state",
        "code_challenge": pkce_s256_challenge(VERIFIER),
        "code_challenge_method": "S256",
        "scope": "agentflow:mcp offline_access",
        "resource": RESOURCE,
    }
    params.update(overrides)
    return {key: value for key, value in params.items() if value is not None}


def _query(location: str) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(location).query).items()}


def _consent_ticket(page: str) -> str:
    match = re.search(r'name="ticket" value="([^"]+)"', page)
    assert match is not None
    return html.unescape(match.group(1))


async def _approve(browser: httpx.AsyncClient, client_id: str) -> str:
    """Walk authorize -> sign-in -> consent and return the authorization code sent to the client."""
    started = await browser.get("/oauth/authorize", params=_authorize_params(client_id))
    callback = await browser.get(
        OIDC_CALLBACK, params={"code": "login-code", "state": _query(started.headers["location"])["state"]}
    )
    approved = await browser.post(
        "/oauth/consent", data={"ticket": _consent_ticket(callback.text), "decision": "approve"}
    )
    assert approved.status_code == 303
    return _query(approved.headers["location"])["code"]


@pytest.mark.parametrize("path", ["/oauth/authorize", "/oauth/callback/oidc", "/oauth/callback/auth0"])
def test_access_log_keeps_the_oauth_route_without_the_query(path: str) -> None:
    from agentflow_core.app.asgi import _UvicornAccessFilter

    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("local", "GET", f"{path}?code=one-time-code&state=private&client_id=client", "1.1", 302),
        None,
    )
    assert _UvicornAccessFilter().filter(record)
    assert record.getMessage() == f'local - "GET {path} HTTP/1.1" 302'


async def test_metadata_advertises_what_claude_needs_to_use_cimd_and_pkce(world: _World) -> None:
    async with _browser() as browser:
        response = await browser.get("/.well-known/oauth-authorization-server")

    body = response.json()
    assert body["issuer"] == BASE_URL
    assert body["authorization_endpoint"] == f"{BASE_URL}/oauth/authorize"
    assert body["token_endpoint"] == f"{BASE_URL}/oauth/token"
    assert body["client_id_metadata_document_supported"] is True
    assert body["token_endpoint_auth_methods_supported"] == ["none"]
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert body["scopes_supported"] == ["agentflow:read", "agentflow:run", "agentflow:mcp", "offline_access"]


@pytest.mark.parametrize(
    "metadata",
    [
        pytest.param(
            {
                "grant_types": ["authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:jwt-bearer"],
                "response_types": ["code"],
            },
            id="claude-published-metadata",
        ),
        pytest.param(
            {"grant_types": ["client_credentials", "authorization_code"], "response_types": ["token", "code"]},
            id="additional-client-capabilities",
        ),
        pytest.param({}, id="omitted-capabilities-use-defaults"),
    ],
)
async def test_cimd_authorization_uses_mutually_supported_capabilities(
    cimd_document: dict[str, Any], metadata: dict[str, Any]
) -> None:
    cimd_document.update(metadata)
    async with _browser() as browser:
        response = await browser.get(
            "/oauth/authorize", params=_authorize_params(CLAUDE_CLIENT_ID, redirect_uri=CLAUDE_CALLBACK)
        )

    assert response.status_code == 302
    assert response.headers["location"].startswith(f"{OIDC_AUTHORIZE_URL}?")
    assert _query(response.headers["location"])["response_type"] == "code"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("grant_types", "authorization_code"),
        ("grant_types", ["authorization_code", {}]),
        ("grant_types", ["refresh_token"]),
        ("response_types", ["token"]),
        ("response_types", ["code", {}]),
    ],
)
async def test_cimd_authorization_rejects_malformed_or_unusable_capabilities(
    cimd_document: dict[str, Any], field: str, value: Any
) -> None:
    cimd_document[field] = value
    async with _browser() as browser:
        response = await browser.get(
            "/oauth/authorize", params=_authorize_params(CLAUDE_CLIENT_ID, redirect_uri=CLAUDE_CALLBACK)
        )

    assert response.status_code == 400
    assert "location" not in response.headers
    assert f"The client metadata document is not acceptable: {field}" in response.text


@pytest.mark.parametrize(
    "metadata",
    [
        {"grant_types": ["authorization_code", "urn:ietf:params:oauth:grant-type:jwt-bearer"]},
        {"response_types": ["code", "token"]},
    ],
)
async def test_dcr_registration_rejects_unsupported_capabilities(metadata: dict[str, Any]) -> None:
    async with _browser() as browser:
        response = await browser.post("/oauth/register", json={"redirect_uris": [CLAUDE_CALLBACK], **metadata})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_client_metadata"
    assert "client_id" not in response.json()


@pytest.mark.parametrize(
    ("login_settings", "login_issuer", "login_url", "token_url", "callback_path"),
    [
        pytest.param("oauth_settings", OIDC_ISSUER, OIDC_AUTHORIZE_URL, OIDC_TOKEN_URL, OIDC_CALLBACK, id="oidc"),
        pytest.param(
            "auth0_settings",
            AUTH0_ISSUER,
            f"{AUTH0_ISSUER}authorize",
            f"{AUTH0_ISSUER}oauth/token",
            AUTH0_CALLBACK,
            id="deprecated-auth0",
        ),
    ],
)
async def test_full_flow_issues_resource_bound_tokens_and_rotating_refresh(
    request: pytest.FixtureRequest,
    world: _World,
    identity_provider: IdentityProvider,
    login_settings: str,
    login_issuer: str,
    login_url: str,
    token_url: str,
    callback_path: str,
) -> None:
    request.getfixturevalue(login_settings)
    async with _browser() as browser:
        client_id = await _register(browser)

        started = await browser.get("/oauth/authorize", params=_authorize_params(client_id))
        assert started.status_code == 302
        assert started.headers["location"].startswith(f"{login_url}?")
        cookie = started.headers["set-cookie"]
        assert "HttpOnly" in cookie and "Secure" in cookie and "Path=/oauth" in cookie and "SameSite=lax" in cookie

        callback = await browser.get(
            callback_path,
            params={"code": "login-code", "state": _query(started.headers["location"])["state"]},
        )
        assert callback.status_code == 200
        assert "Sales Agent" in callback.text and "an application on this computer" in callback.text
        assert "frame-ancestors 'none'" in callback.headers["content-security-policy"]
        # Browsers send ``Origin: null`` on a form POST from a ``no-referrer`` page, which the consent check rejects.
        assert callback.headers["referrer-policy"] == "same-origin"
        assert identity_provider.urls == [token_url]
        exchanged_form = identity_provider.form()
        assert (exchanged_form["code"], exchanged_form["redirect_uri"]) == ("login-code", f"{BASE_URL}{callback_path}")

        approved = await browser.post(
            "/oauth/consent", data={"ticket": _consent_ticket(callback.text), "decision": "approve"}
        )
        assert approved.status_code == 303
        location = approved.headers["location"]
        assert location.startswith(LOOPBACK_REDIRECT + "?")
        returned = _query(location)
        assert (returned["state"], returned["iss"]) == ("client-state", BASE_URL)

        exchanged = await browser.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": returned["code"],
                "redirect_uri": LOOPBACK_REDIRECT,
                "client_id": client_id,
                "code_verifier": VERIFIER,
                "resource": RESOURCE,
            },
        )
        assert exchanged.status_code == 200
        assert exchanged.headers["cache-control"] == "no-store"
        tokens = exchanged.json()
        assert tokens["token_type"] == "Bearer"
        assert tokens["scope"] == "agentflow:read offline_access"
        claims = verify_access_token(tokens["access_token"], resource=RESOURCE)
        assert (claims.subject, claims.tenant, claims.public_id, claims.client_id) == (
            "idp-user-1",
            TENANT,
            PUBLIC_ID,
            client_id,
        )
        assert (claims.permissions, claims.login_issuer) == (("agents:read",), login_issuer)

        refreshed = await browser.post(
            "/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id},
        )
        assert refreshed.status_code == 200
        assert refreshed.json()["refresh_token"] != tokens["refresh_token"]


@pytest.mark.parametrize(
    "redirect_uri",
    [
        pytest.param("https://evil.test/callback", id="outside-policy"),
        pytest.param(CLAUDE_CALLBACK, id="allowed-but-not-registered-by-client"),
        pytest.param("http://localhost:4567/other", id="loopback-other-path"),
    ],
)
async def test_unregistered_redirect_uri_gets_an_error_page_never_a_redirect(world: _World, redirect_uri: str) -> None:
    async with _browser() as browser:
        client_id = await _register(browser)
        response = await browser.get("/oauth/authorize", params=_authorize_params(client_id, redirect_uri=redirect_uri))

    assert response.status_code == 400
    assert "location" not in response.headers
    assert "not registered" in response.text


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"resource": f"{BASE_URL}/mcp/x/not-a-public-id"}, "invalid_target"),
        ({"resource": f"https://other.test/mcp/x/{PUBLIC_ID}"}, "invalid_target"),
        ({"resource": None}, "invalid_target"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge": None}, "invalid_request"),
        ({"scope": "agentflow:mcp admin"}, "invalid_scope"),
        ({"response_type": "token"}, "unsupported_response_type"),
    ],
)
async def test_invalid_authorization_requests_are_returned_to_the_validated_redirect(
    world: _World, overrides: dict[str, str | None], error: str
) -> None:
    async with _browser() as browser:
        client_id = await _register(browser)
        response = await browser.get("/oauth/authorize", params=_authorize_params(client_id, **overrides))

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(LOOPBACK_REDIRECT + "?")
    assert (_query(location)["error"], _query(location)["state"]) == (error, "client-state")


async def test_callback_in_a_browser_without_the_binding_cookie_is_refused(
    world: _World, identity_provider: IdentityProvider
) -> None:
    async with _browser() as victim, _browser() as attacker:
        client_id = await _register(attacker)
        started = await attacker.get("/oauth/authorize", params=_authorize_params(client_id))
        # Login CSRF: the attacker's state is replayed in the victim's browser.
        response = await victim.get(
            OIDC_CALLBACK,
            params={"code": "login-code", "state": _query(started.headers["location"])["state"]},
        )

    assert response.status_code == 403
    assert "different browser" in response.text
    assert identity_provider.requests == []


@pytest.mark.protected_behavior("agent-mcp-callback-belongs-to-the-configured-login")
@pytest.mark.parametrize(
    ("login_settings", "other_callback"),
    [("oauth_settings", AUTH0_CALLBACK), ("auth0_settings", OIDC_CALLBACK)],
    ids=["oidc", "deprecated-auth0"],
)
async def test_each_login_accepts_only_its_own_callback(
    request: pytest.FixtureRequest,
    world: _World,
    identity_provider: IdentityProvider,
    login_settings: str,
    other_callback: str,
) -> None:
    request.getfixturevalue(login_settings)
    async with _browser() as browser:
        client_id = await _register(browser)
        started = await browser.get("/oauth/authorize", params=_authorize_params(client_id))
        # A valid state in the right browser: only the path is wrong.
        response = await browser.get(
            other_callback, params={"code": "login-code", "state": _query(started.headers["location"])["state"]}
        )

    assert response.status_code == 404
    assert "location" not in response.headers
    assert identity_provider.requests == []


async def test_a_login_that_cannot_start_returns_a_retryable_error_to_the_client(
    world: _World, identity_provider: IdentityProvider
) -> None:
    async with _browser() as browser:
        client_id = await _register(browser)
        identity_provider.discovery = ConnectionError("unreachable")
        response = await browser.get("/oauth/authorize", params=_authorize_params(client_id))

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(LOOPBACK_REDIRECT + "?")
    assert (_query(location)["error"], _query(location)["state"]) == ("temporarily_unavailable", "client-state")


@pytest.mark.parametrize(
    ("retryable", "error"), [(True, "temporarily_unavailable"), (False, "access_denied")], ids=["outage", "refused"]
)
async def test_a_failed_sign_in_tells_the_client_whether_to_retry(
    world: _World, monkeypatch: pytest.MonkeyPatch, retryable: bool, error: str
) -> None:
    async def refuse(_config: Any, _tokens: Any) -> UpstreamUser:
        raise UpstreamLoginError("Not this time.", retryable=retryable)

    monkeypatch.setattr(routes, "resolve_upstream_user", refuse)
    async with _browser() as browser:
        client_id = await _register(browser)
        started = await browser.get("/oauth/authorize", params=_authorize_params(client_id))
        response = await browser.get(
            OIDC_CALLBACK, params={"code": "login-code", "state": _query(started.headers["location"])["state"]}
        )

    returned = _query(response.headers["location"])
    assert (returned["error"], returned["error_description"]) == (error, "Not this time.")
    assert world.store.created == 0


async def test_consent_post_without_the_binding_cookie_creates_no_grant(world: _World) -> None:
    async with _browser() as browser, _browser() as cross_site:
        client_id = await _register(browser)
        started = await browser.get("/oauth/authorize", params=_authorize_params(client_id))
        callback = await browser.get(
            OIDC_CALLBACK,
            params={"code": "login-code", "state": _query(started.headers["location"])["state"]},
        )
        response = await cross_site.post(
            "/oauth/consent", data={"ticket": _consent_ticket(callback.text), "decision": "approve"}
        )

    assert response.status_code == 403
    assert world.store.created == 0


async def test_user_who_cannot_use_the_agent_is_denied_before_consent(world: _World) -> None:
    world.agent_accessible = False
    async with _browser() as browser:
        client_id = await _register(browser)
        started = await browser.get("/oauth/authorize", params=_authorize_params(client_id))
        response = await browser.get(
            OIDC_CALLBACK,
            params={"code": "login-code", "state": _query(started.headers["location"])["state"]},
        )

    assert response.status_code == 302
    assert _query(response.headers["location"])["error"] == "access_denied"
    assert world.store.created == 0


async def test_code_is_single_use_and_bound_to_the_pkce_verifier(world: _World) -> None:
    async with _browser() as browser:
        client_id = await _register(browser)
        code = await _approve(browser, client_id)
        exchange = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": LOOPBACK_REDIRECT,
            "client_id": client_id,
            "resource": RESOURCE,
        }

        wrong_verifier = await browser.post("/oauth/token", data={**exchange, "code_verifier": "y" * 64})
        replay = await browser.post("/oauth/token", data={**exchange, "code_verifier": VERIFIER})

    assert (wrong_verifier.status_code, wrong_verifier.json()["error"]) == (400, "invalid_grant")
    assert (replay.status_code, replay.json()["error"]) == (400, "invalid_grant")


@pytest.mark.parametrize(
    ("data", "status_code", "error"),
    [
        (
            {"grant_type": "authorization_code", "code": "", "client_secret": "s"},
            401,
            "invalid_client",
        ),
        ({"grant_type": "password", "client_id": "c"}, 400, "unsupported_grant_type"),
        (
            {"grant_type": "refresh_token", "client_id": "c", "refresh_token": "acme.forged", "resource": RESOURCE},
            400,
            "invalid_grant",
        ),
        (
            {"grant_type": "refresh_token", "client_id": "c", "refresh_token": "x", "resource": f"{BASE_URL}/other"},
            400,
            "invalid_target",
        ),
    ],
)
async def test_token_endpoint_rejects_malformed_requests_at_the_boundary(
    world: _World, data: dict[str, str], status_code: int, error: str
) -> None:
    async with _browser() as browser:
        response = await browser.post("/oauth/token", data=data)

    assert (response.status_code, response.json()["error"]) == (status_code, error)


async def test_code_minted_for_another_tenant_prefix_never_reaches_a_database(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    bound_tenants: list[str] = []
    monkeypatch.setattr(routes, "set_current_tenant", bound_tenants.append)
    forged = "globex." + new_opaque_token(TENANT).partition(".")[2]
    async with _browser() as browser:
        response = await browser.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": forged,
                "redirect_uri": LOOPBACK_REDIRECT,
                "client_id": "c",
                "code_verifier": VERIFIER,
            },
        )

    assert response.json()["error"] == "invalid_grant"
    assert bound_tenants == []


async def test_registration_keeps_only_permitted_redirects_in_the_signed_client_id(monkeypatch) -> None:
    loopback = "http://localhost:8787/callback"
    other = CURSOR_WEB + "?extra=1"
    monkeypatch.setattr(settings, "AGENT_MCP_ALLOWED_REDIRECT_URIS", CURSOR_WEB)
    async with _browser() as browser:
        response = await browser.post(
            "/oauth/register", json={"redirect_uris": [CURSOR_NATIVE, CURSOR_WEB, loopback, other]}
        )
        assert response.status_code == 201
        assert response.json()["redirect_uris"] == [CURSOR_WEB, loopback]
        client_id = response.json()["client_id"]
        # A later policy expansion cannot resurrect a callback discarded at registration.
        monkeypatch.setattr(settings, "AGENT_MCP_ALLOWED_REDIRECT_URIS", f"{CURSOR_WEB},{other}")
        for uri in (CURSOR_NATIVE, other):
            denied = await browser.get("/oauth/authorize", params=_authorize_params(client_id, redirect_uri=uri))
            assert denied.status_code == 400
            assert "location" not in denied.headers
        started = await browser.get("/oauth/authorize", params=_authorize_params(client_id, redirect_uri=CURSOR_WEB))
        assert started.status_code == 302
        assert started.headers["location"].startswith(f"{OIDC_AUTHORIZE_URL}?")


@pytest.mark.parametrize(
    "redirects",
    [
        [CURSOR_NATIVE, "https://evil.test/callback"],
        [CLAUDE_CALLBACK, None],
        [CLAUDE_CALLBACK, "x" * 513],
        [CLAUDE_CALLBACK, *([CURSOR_NATIVE] * 10)],
    ],
)
async def test_registration_refuses_unusable_or_malformed_redirect_lists(redirects) -> None:
    async with _browser() as browser:
        response = await browser.post("/oauth/register", json={"redirect_uris": redirects})

    assert (response.status_code, response.json()["error"]) == (400, "invalid_redirect_uri")
    assert "client_id" not in response.json()


@pytest.mark.parametrize("stage", ["callback", "consent"])
async def test_removing_a_redirect_during_sign_in_blocks_that_destination(
    world: _World, monkeypatch, stage: str
) -> None:
    async with _browser() as browser:
        registered = await browser.post("/oauth/register", json={"redirect_uris": [CLAUDE_CALLBACK, LOOPBACK_REDIRECT]})
        params = _authorize_params(registered.json()["client_id"], redirect_uri=CLAUDE_CALLBACK)
        started = await browser.get("/oauth/authorize", params=params)
        callback_params = {"code": "login-code", "state": _query(started.headers["location"])["state"]}
        if stage == "callback":
            monkeypatch.setattr(settings, "AGENT_MCP_ALLOWED_REDIRECT_URIS", "")
            response = await browser.get(OIDC_CALLBACK, params=callback_params)
        else:
            callback = await browser.get(OIDC_CALLBACK, params=callback_params)
            monkeypatch.setattr(settings, "AGENT_MCP_ALLOWED_REDIRECT_URIS", "")
            response = await browser.post(
                "/oauth/consent", data={"ticket": _consent_ticket(callback.text), "decision": "approve"}
            )

    assert response.status_code == 400
    assert "location" not in response.headers
    assert "no longer permitted" in response.text
    assert world.store.created == 0


@pytest.mark.parametrize("stage", ["callback", "approve", "deny"])
async def test_sign_in_refuses_a_destination_removed_from_the_client_document(
    world: _World, cimd_document: dict[str, Any], stage: str
) -> None:
    async with _browser() as browser:
        params = _authorize_params(CLAUDE_CLIENT_ID, redirect_uri=CLAUDE_CALLBACK)
        started = await browser.get("/oauth/authorize", params=params)
        callback_params = {"code": "login-code", "state": _query(started.headers["location"])["state"]}
        ticket = None
        if stage != "callback":
            page = await browser.get(OIDC_CALLBACK, params=callback_params)
            ticket = _consent_ticket(page.text)

        cimd_document["redirect_uris"] = [LOOPBACK_REDIRECT]
        clients.cimd_cache.clear()
        if ticket is None:
            response = await browser.get(OIDC_CALLBACK, params=callback_params)
        else:
            response = await browser.post("/oauth/consent", data={"ticket": ticket, "decision": stage})

    assert response.status_code == 400
    assert "location" not in response.headers
    assert "not registered" in response.text
    assert world.store.created == 0


async def test_unexposed_resource_is_denied_after_login(world: _World) -> None:
    async with _browser() as browser:
        client_id = await _register(browser)
        started = await browser.get(
            "/oauth/authorize", params=_authorize_params(client_id, resource=f"{BASE_URL}/mcp/x/{OTHER_PUBLIC_ID}")
        )
        response = await browser.get(
            OIDC_CALLBACK,
            params={"code": "login-code", "state": _query(started.headers["location"])["state"]},
        )

    assert _query(response.headers["location"])["error"] == "access_denied"


@pytest.mark.protected_behavior("agent-mcp-upstream-refresh-token-is-encrypted")
async def test_the_upstream_session_is_kept_encrypted_for_read_only_and_execution_grants(world: _World) -> None:
    from agentflow_core.utils.encryption import get_encryption_service

    async with _browser() as browser:
        client_id = await _register(browser)
        await _approve(browser, client_id)
        world.enabled_tools = ("get_prompt", "ask_agent")
        started = await browser.get("/oauth/authorize", params=_authorize_params(client_id))
        callback = await browser.get(
            OIDC_CALLBACK,
            params={"code": "login-code", "state": _query(started.headers["location"])["state"]},
        )
        await browser.post("/oauth/consent", data={"ticket": _consent_ticket(callback.text), "decision": "approve"})

    read_only, can_run = list(world.store.by_code.values())
    # Read-only tokens also renew from current upstream authority; no grant relies on a permanent login snapshot.
    assert "offline_access" in parse_qs(urlsplit(started.headers["location"]).query)["scope"][0]
    read_only_stored = read_only["upstream_refresh_token_encrypted"]
    assert "upstream-refresh-token" not in read_only_stored
    assert get_encryption_service().decrypt(read_only_stored) == "upstream-refresh-token"
    stored = can_run["upstream_refresh_token_encrypted"]
    assert "upstream-refresh-token" not in stored and "upstream-refresh-token" not in callback.text
    assert get_encryption_service().decrypt(stored) == "upstream-refresh-token"
    assert "run this agent as you" in callback.text
    assert read_only["scope"] == "agentflow:read offline_access"
    assert can_run["scope"] == "agentflow:read agentflow:run offline_access"


async def test_consent_snapshot_does_not_widen_and_no_offline_request_issues_no_refresh(world: _World) -> None:
    async with _browser() as browser:
        client_id = await _register(browser)
        started = await browser.get("/oauth/authorize", params=_authorize_params(client_id, scope="agentflow:read"))
        callback = await browser.get(
            OIDC_CALLBACK,
            params={"code": "login-code", "state": _query(started.headers["location"])["state"]},
        )
        assert callback.status_code == 200
        assert "read this agent's prompt" in callback.text
        assert "skills</li>" not in callback.text
        assert "knowledge bases" not in callback.text
        assert "run this agent as you" not in callback.text
        world.enabled_tools = ("get_prompt", "ask_agent")
        approved = await browser.post(
            "/oauth/consent", data={"ticket": _consent_ticket(callback.text), "decision": "approve"}
        )
        exchanged = await browser.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": _query(approved.headers["location"])["code"],
                "redirect_uri": LOOPBACK_REDIRECT,
                "client_id": client_id,
                "code_verifier": VERIFIER,
                "resource": RESOURCE,
            },
        )
        assert exchanged.status_code == 200
        tokens = exchanged.json()
        assert tokens["scope"] == "agentflow:read"
        assert "refresh_token" not in tokens
        assert verify_access_token(tokens["access_token"], resource=RESOURCE).scopes == frozenset({"agentflow:read"})


@pytest.mark.parametrize(
    ("enabled", "target", "scope", "error"),
    [
        (False, f"{BASE_URL}/mcp/inbox", "agentflow:inbox", "invalid_target"),
        (True, f"{BASE_URL}/mcp/inbox/", "agentflow:inbox", "invalid_target"),
        (True, RESOURCE, "agentflow:inbox", "invalid_scope"),
        (True, f"{BASE_URL}/mcp/inbox", "agentflow:mcp", "invalid_scope"),
        (True, f"{BASE_URL}/mcp/inbox", "agentflow:inbox agentflow:run", "invalid_scope"),
    ],
)
async def test_authorize_rejects_cross_resource_scopes_and_noncanonical_targets(
    monkeypatch, enabled: bool, target: str, scope: str, error: str
) -> None:
    monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", enabled)
    async with _browser() as browser:
        client_id = await _register(browser)
        params = _authorize_params(client_id, resource=target, scope=scope)
        denied = await browser.get("/oauth/authorize", params=params)
    assert denied.status_code == 302
    assert _query(denied.headers["location"])["error"] == error


async def test_inbox_discovery_and_login_use_only_inbox_capabilities(monkeypatch, world: _World) -> None:
    monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", True)
    async with _browser() as browser:
        metadata = await browser.get("/.well-known/oauth-authorization-server")
        assert metadata.json()["scopes_supported"] == [
            "agentflow:read",
            "agentflow:run",
            "agentflow:mcp",
            "offline_access",
            "agentflow:inbox",
        ]
        client_id = await _register(browser)
        params = _authorize_params(client_id, resource=f"{BASE_URL}/mcp/inbox", scope=None)
        login = await browser.get("/oauth/authorize", params=params)
        state = _query(login.headers["location"])["state"]
        response = await browser.get(OIDC_CALLBACK, params={"state": state, "code": "login-code"})
        assert response.status_code == 200
        assert "see, create and answer your decisions" in response.text
        denied = await browser.post(
            "/oauth/consent", data={"ticket": _consent_ticket(response.text), "decision": "deny"}
        )
    assert denied.status_code == 303
    assert _query(denied.headers["location"])["error"] == "access_denied"
    assert world.store.created == 0


@pytest.mark.parametrize("inbox_enabled", [False, True])
async def test_real_mcp_router_keeps_agent_sign_in_available_independently_of_inbox(
    monkeypatch: pytest.MonkeyPatch, inbox_enabled: bool
) -> None:
    from agentflow_core.app import asgi

    monkeypatch.setattr(settings, "AGENT_MCP_SERVER_ENABLED", True)
    monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", inbox_enabled)
    app = FastAPI()
    monkeypatch.setattr(asgi, "app", app)
    asgi._mount_routers()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as client:
        agent_path = f"/mcp/x/{PUBLIC_ID}"
        metadata = "/.well-known/oauth-protected-resource"
        assert (await client.get(metadata + agent_path)).json()["resource"] == BASE_URL + agent_path
        assert (await client.post(agent_path)).status_code == 401
        auth = await client.get("/.well-known/oauth-authorization-server")
        assert ("agentflow:inbox" in auth.json()["scopes_supported"]) == inbox_enabled
        inbox = await client.get(metadata + "/mcp/inbox")
        challenge = await client.post("/mcp/inbox")
        if inbox_enabled:
            assert inbox.json()["resource"] == BASE_URL + "/mcp/inbox"
            assert inbox.json()["scopes_supported"] == ["agentflow:inbox", "offline_access"]
            assert challenge.status_code == 401
            assert 'scope="agentflow:inbox"' in challenge.headers["www-authenticate"]
        else:
            assert (inbox.status_code, challenge.status_code) == (404, 404)
