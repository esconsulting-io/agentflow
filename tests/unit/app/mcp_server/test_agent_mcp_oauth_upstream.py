"""The upstream login handoff: where the browser and AgentFlow's credentials are sent, and whose identity comes back."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest

from agentflow_core.app.mcp_server.oauth.config import load_oauth_server_config
from agentflow_core.app.mcp_server.oauth.upstream import (
    UpstreamDelegationError,
    UpstreamLoginError,
    UpstreamTokens,
    exchange_upstream_code,
    refresh_upstream_tokens,
    resolve_upstream_user,
    revoke_upstream_refresh_token,
    upstream_authorize_url,
)
from agentflow_core.app.middleware.auth import principals as auth_principals, routing as auth_routing
from agentflow_core.app.middleware.auth.claims import CLAIM_KEY_PREFIX
from agentflow_core.config.settings import settings
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.signed_tokens import LegacyAuth0Issuer
from tests.unit.app.mcp_server.agent_mcp_oauth_support import (
    AUTH0_ISSUER,
    BASE_URL,
    OIDC_AUTHORIZE_URL,
    OIDC_ISSUER,
    OIDC_REVOCATION_URL,
    OIDC_TOKEN_URL,
    TENANT,
    IdentityProvider,
)

SUBJECT = "google-oauth2|1234567890"


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


# --- where the browser is sent ----------------------------------------------------------------------------------------


async def test_the_login_url_is_the_discovered_endpoint_without_an_audience_unless_one_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = await upstream_authorize_url(load_oauth_server_config(), state="ticket")

    assert url.partition("?")[0] == OIDC_AUTHORIZE_URL
    assert _query(url) == {
        "response_type": ["code"],
        "client_id": ["oidc-client"],
        "redirect_uri": [f"{BASE_URL}/oauth/callback/oidc"],
        "scope": ["openid profile email offline_access"],
        "state": ["ticket"],
    }

    monkeypatch.setattr(settings, "AGENT_MCP_OIDC_AUDIENCE", "agentflow-api")
    monkeypatch.setattr(settings, "AGENT_MCP_OIDC_SCOPES", "openid api://agentflow/access")
    query = _query(await upstream_authorize_url(load_oauth_server_config(), state="ticket"))
    assert (query["audience"], query["scope"]) == (["agentflow-api"], ["openid api://agentflow/access"])


async def test_configured_endpoints_are_used_as_written_without_discovery(
    monkeypatch: pytest.MonkeyPatch, identity_provider: IdentityProvider
) -> None:
    monkeypatch.setattr(settings, "AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT", "https://idp.example.test/login?p=policy")
    monkeypatch.setattr(settings, "AGENT_MCP_OIDC_TOKEN_ENDPOINT", "http://keycloak:8080/token")
    config = load_oauth_server_config()

    url = await upstream_authorize_url(config, state="ticket")
    await exchange_upstream_code(config, "code")
    await revoke_upstream_refresh_token(config, "stored-refresh-token")

    assert url.startswith("https://idp.example.test/login?p=policy&response_type=code&")
    # No revocation endpoint is configured, so the credentials go to the token endpoint only.
    assert identity_provider.urls == ["http://keycloak:8080/token"]
    assert identity_provider.discovery_urls == []


@pytest.mark.usefixtures("auth0_settings")
async def test_the_deprecated_auth0_login_url_is_unchanged(identity_provider: IdentityProvider) -> None:
    url = await upstream_authorize_url(load_oauth_server_config(), state="ticket")

    assert url == (
        f"{AUTH0_ISSUER}authorize?response_type=code&client_id=auth0-client"
        "&redirect_uri=https%3A%2F%2Fapi.agentflow.test%2Foauth%2Fcallback%2Fauth0"
        "&scope=openid+profile+email+offline_access&audience=https%3A%2F%2Fapi.example.test&state=ticket"
    )
    assert identity_provider.discovery_urls == []


# --- where the client secret and tokens are sent ----------------------------------------------------------------------


@pytest.mark.parametrize("issuer", [OIDC_ISSUER, f"{OIDC_ISSUER}/"], ids=["no-trailing-slash", "trailing-slash"])
async def test_the_code_is_exchanged_at_the_discovered_token_endpoint(
    monkeypatch: pytest.MonkeyPatch, identity_provider: IdentityProvider, issuer: str
) -> None:
    monkeypatch.setattr(settings, "AGENT_MCP_OIDC_ISSUER", issuer)
    identity_provider.discovery["issuer"] = issuer

    tokens = await exchange_upstream_code(load_oauth_server_config(), "one-time-code")

    assert tokens == UpstreamTokens("upstream-access-token", None, "upstream-refresh-token")
    assert identity_provider.discovery_urls == [f"{OIDC_ISSUER}/.well-known/openid-configuration"]
    assert identity_provider.urls == [OIDC_TOKEN_URL]
    assert identity_provider.form() == {
        "grant_type": "authorization_code",
        "client_id": "oidc-client",
        "client_secret": "oidc-secret",
        "code": "one-time-code",
        "redirect_uri": f"{BASE_URL}/oauth/callback/oidc",
    }


async def _assert_login_and_refresh_are_retryable_and_send_nothing(provider: IdentityProvider) -> None:
    config = load_oauth_server_config()
    with pytest.raises(UpstreamLoginError) as authorize_error:
        await upstream_authorize_url(config, state="ticket")
    with pytest.raises(UpstreamLoginError) as exchange_error:
        await exchange_upstream_code(config, "one-time-code")
    with pytest.raises(UpstreamDelegationError) as refresh_error:
        await refresh_upstream_tokens(config, "stored-refresh-token")

    assert (authorize_error.value.retryable, exchange_error.value.retryable) == (True, True)
    assert refresh_error.value.reconnect is False
    assert provider.requests == []


@pytest.mark.protected_behavior("agent-mcp-discovery-failure-never-falls-back")
async def test_a_discovery_failure_is_retryable_and_never_guesses_a_path(identity_provider: IdentityProvider) -> None:
    identity_provider.discovery = ConnectionError("unreachable")

    await _assert_login_and_refresh_are_retryable_and_send_nothing(identity_provider)


@pytest.mark.protected_behavior("agent-mcp-discovered-endpoints-are-checked-before-use")
@pytest.mark.parametrize("field", ["authorization_endpoint", "token_endpoint"])
@pytest.mark.parametrize(
    "url",
    [
        pytest.param("http://93.184.215.14/endpoint", id="http"),
        pytest.param("https://10.0.0.5/endpoint", id="private-address"),
        pytest.param("https://localhost/endpoint", id="loopback"),
        pytest.param("https://user:secret@93.184.215.14/endpoint", id="credentials-in-url"),
        pytest.param(None, id="missing"),
    ],
)
async def test_no_credential_is_sent_when_a_discovered_endpoint_is_unsafe(
    identity_provider: IdentityProvider, field: str, url: str | None
) -> None:
    identity_provider.discovery[field] = url

    await _assert_login_and_refresh_are_retryable_and_send_nothing(identity_provider)


async def test_local_development_accepts_discovered_endpoints_on_the_local_network(
    monkeypatch: pytest.MonkeyPatch, identity_provider: IdentityProvider
) -> None:
    monkeypatch.setattr(settings, "LOCAL_DEVELOPMENT", True)
    identity_provider.discovery["token_endpoint"] = "http://keycloak:8080/token"

    await exchange_upstream_code(load_oauth_server_config(), "one-time-code")

    assert identity_provider.urls == ["http://keycloak:8080/token"]


@pytest.mark.protected_behavior("agent-mcp-credentials-never-follow-a-redirect")
async def test_credentials_are_never_resent_to_a_redirect_target(identity_provider: IdentityProvider) -> None:
    identity_provider.response = httpx.Response(307, headers={"location": "https://evil.test/collect"})
    config = load_oauth_server_config()

    with pytest.raises(UpstreamLoginError):
        await exchange_upstream_code(config, "one-time-code")
    with pytest.raises(UpstreamDelegationError):
        await refresh_upstream_tokens(config, "stored-refresh-token")
    await revoke_upstream_refresh_token(config, "stored-refresh-token")

    assert identity_provider.urls == [OIDC_TOKEN_URL, OIDC_TOKEN_URL, OIDC_REVOCATION_URL]


@pytest.mark.protected_behavior("agent-mcp-code-exchange-never-logs-the-response")
@pytest.mark.parametrize(
    ("error", "logged_error"),
    [("invalid_grant", "invalid_grant"), ("code one-time-code was already used", ""), ("one-time-code", "")],
    ids=["error-code", "free-text", "the-code"],
)
async def test_a_refused_code_exchange_logs_the_oauth_error_and_never_the_response(
    identity_provider: IdentityProvider, caplog: pytest.LogCaptureFixture, error: str, logged_error: str
) -> None:
    body = {"error": error, "error_description": "code one-time-code", "access_token": "opaque-token"}
    identity_provider.response = httpx.Response(400, json=body)

    with caplog.at_level(logging.DEBUG), pytest.raises(UpstreamLoginError):
        await exchange_upstream_code(load_oauth_server_config(), "one-time-code")

    (record,) = [r for r in caplog.records if getattr(r, "event", None) == "agent_mcp.oauth.upstream_exchange_failed"]
    assert record.data == {"status": 400, "error": logged_error}
    logged = "\n".join(str(r.__dict__) for r in caplog.records)
    assert "one-time-code" not in logged
    assert "opaque-token" not in logged


# --- a refused refresh token ------------------------------------------------------------------------------------------


async def test_delegation_never_logs_a_refresh_token_echoed_as_the_provider_error(
    identity_provider: IdentityProvider, caplog: pytest.LogCaptureFixture
) -> None:
    identity_provider.response = httpx.Response(400, json={"error": "opaque_refresh_value"})
    with caplog.at_level(logging.DEBUG), pytest.raises(UpstreamDelegationError) as failure:
        await refresh_upstream_tokens(load_oauth_server_config(), "opaque_refresh_value")

    assert failure.value.reconnect is False
    (record,) = [
        r for r in caplog.records if getattr(r, "event", None) == "agent_mcp.delegation.upstream_refresh_failed"
    ]
    assert record.data == {"status": 400, "error": ""}
    assert "opaque_refresh_value" not in str([r.__dict__ for r in caplog.records])


@pytest.mark.parametrize(
    ("status", "error", "oidc_reconnect", "auth0_reconnect"),
    [
        (400, "invalid_grant", True, True),
        (403, "access_denied", True, True),
        (400, "interaction_required", True, False),
        # Auth0 ends a session with this error; Keycloak reports AgentFlow's own wrong client secret with it, which
        # must not drop every user's stored sign-in.
        (401, "unauthorized_client", False, True),
        (401, "invalid_client", False, False),
        (500, "invalid_grant", False, False),
        (400, {"code": "invalid_grant"}, False, False),
    ],
)
async def test_only_a_refusal_of_the_users_session_asks_for_a_new_sign_in(
    request: pytest.FixtureRequest,
    identity_provider: IdentityProvider,
    status: int,
    error: object,
    oidc_reconnect: bool,
    auth0_reconnect: bool,
) -> None:
    identity_provider.response = httpx.Response(status, json={"error": error})

    with pytest.raises(UpstreamDelegationError) as oidc_error:
        await refresh_upstream_tokens(load_oauth_server_config(), "stored-refresh-token")
    request.getfixturevalue("auth0_settings")
    with pytest.raises(UpstreamDelegationError) as auth0_error:
        await refresh_upstream_tokens(load_oauth_server_config(), "stored-refresh-token")

    assert (oidc_error.value.reconnect, auth0_error.value.reconnect) == (oidc_reconnect, auth0_reconnect)
    assert identity_provider.urls == [OIDC_TOKEN_URL, f"{AUTH0_ISSUER}oauth/token"]


# --- ending the upstream session --------------------------------------------------------------------------------------


async def test_revocation_uses_the_discovered_endpoint(identity_provider: IdentityProvider) -> None:
    await revoke_upstream_refresh_token(load_oauth_server_config(), "stored-refresh-token")

    assert identity_provider.urls == [OIDC_REVOCATION_URL]
    assert identity_provider.form() == {
        "client_id": "oidc-client",
        "client_secret": "oidc-secret",
        "token": "stored-refresh-token",
        "token_type_hint": "refresh_token",
    }


@pytest.mark.parametrize("revocation_endpoint", [None, "https://10.0.0.5/revoke"], ids=["missing", "private-address"])
async def test_revocation_sends_nothing_without_a_safe_endpoint(
    identity_provider: IdentityProvider, revocation_endpoint: str | None
) -> None:
    identity_provider.discovery["revocation_endpoint"] = revocation_endpoint

    await revoke_upstream_refresh_token(load_oauth_server_config(), "stored-refresh-token")

    assert identity_provider.requests == []


@pytest.mark.usefixtures("auth0_settings")
async def test_the_deprecated_auth0_login_still_revokes_at_auth0(identity_provider: IdentityProvider) -> None:
    await revoke_upstream_refresh_token(load_oauth_server_config(), "stored-refresh-token")

    assert identity_provider.urls == [f"{AUTH0_ISSUER}oauth/revoke"]
    assert identity_provider.requests[0].headers["content-type"] == "application/json"


# --- whose identity comes back ----------------------------------------------------------------------------------------


def _id_token(**overrides: Any) -> str:
    claims = {"iss": OIDC_ISSUER, "aud": "oidc-client", "sub": SUBJECT, "email": "pat@acme.test", "name": "Pat"}
    claims = {name: value for name, value in {**claims, **overrides}.items() if value is not None}
    return jwt.encode(claims, "unrelated-key-the-server-never-checks", algorithm="HS256")


@pytest.fixture
def verified_token(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """What the user verifier says about the access token: its credential class and the issuer it belongs to."""
    verified = {"kind": "user", "issuer": OIDC_ISSUER}

    async def verify(_request: Any, token: str, *, purpose: str) -> tuple[str, dict[str, Any]]:
        assert (token, purpose) == ("upstream-access-token", "user")
        return verified["kind"], {"sub": SUBJECT, "permissions": ["chat:use"]}

    async def build(claims: dict[str, Any], *, raw_token: str, request: Any) -> AuthenticatedPrincipal:
        # Like the real builder: the identity is (provider, issuer, raw subject), and an access token carries no email.
        identity = PrincipalRef(provider="oidc", issuer=verified["issuer"], subject=claims["sub"], kind="human")
        return AuthenticatedPrincipal(identity=identity, tenant_name=TENANT, email=None, name=None)

    monkeypatch.setattr(auth_routing, "verify_token_for_request", verify)
    monkeypatch.setattr("agentflow_core.app.mcp_server.oauth.upstream.verify_token_for_request", verify)
    monkeypatch.setattr(auth_principals, "build_user_principal", build)
    monkeypatch.setattr("agentflow_core.app.mcp_server.oauth.upstream.build_user_principal", build)
    return verified


@pytest.mark.usefixtures("verified_token")
@pytest.mark.parametrize("login_issuer", [OIDC_ISSUER, f"{OIDC_ISSUER}/"], ids=["login", "login-slash"])
@pytest.mark.parametrize("id_token_issuer", [OIDC_ISSUER, f"{OIDC_ISSUER}/"], ids=["id-token", "id-token-slash"])
async def test_grant_subject_is_the_raw_subject_so_mcp_and_rest_share_one_identity(
    monkeypatch: pytest.MonkeyPatch, login_issuer: str, id_token_issuer: str
) -> None:
    monkeypatch.setattr(settings, "AGENT_MCP_OIDC_ISSUER", login_issuer)
    tokens = UpstreamTokens("upstream-access-token", _id_token(iss=id_token_issuer))

    user = await resolve_upstream_user(load_oauth_server_config(), tokens)

    # The MCP route rebuilds the principal from ``sub``; a canonical ``afp:`` id here would be wrapped a second time
    # and give the user a different identity (and different KB ownership) over MCP than over REST.
    assert user.subject == SUBJECT
    assert not user.subject.startswith("afp:")
    assert (user.tenant, user.email, user.name, user.permissions) == (TENANT, "pat@acme.test", "Pat", ("chat:use",))


@pytest.mark.usefixtures("verified_token")
@pytest.mark.parametrize(
    "id_token",
    [
        None,
        _id_token(iss="https://evil.test/"),
        _id_token(iss=None),
        _id_token(aud="another-client"),
        _id_token(sub="google-oauth2|someone-else"),
        "not-a-jwt",
        # Broken Unicode has no UTF-8 encoding, so the consent page could not show it.
        _id_token(email="pat\ud800@acme.test", name="Pat\ud800"),
        # The grant stores the name, and no MCP request could sign in with one a principal may not hold.
        _id_token(email=None, name="n" * 256),
    ],
)
async def test_profile_ignores_id_tokens_that_are_not_for_this_login_or_cannot_be_used(id_token: str | None) -> None:
    user = await resolve_upstream_user(load_oauth_server_config(), UpstreamTokens("upstream-access-token", id_token))

    assert (user.subject, user.email, user.name) == (SUBJECT, None, None)


@pytest.mark.protected_behavior("agent-mcp-login-refuses-another-issuers-token")
@pytest.mark.parametrize(
    ("field", "value"),
    [
        # The MCP route rebuilds the user from the configured issuer and this subject, so accepting the token would
        # sign this person in as the configured issuer's user with the same subject.
        pytest.param("issuer", "https://other-trusted.example.test", id="another-trusted-issuer"),
        pytest.param("kind", "admin_provider", id="not-the-built-in-user-verifier"),
    ],
)
async def test_an_access_token_that_is_not_the_login_issuers_user_token_is_refused(
    verified_token: dict[str, str], field: str, value: str
) -> None:
    verified_token[field] = value

    with pytest.raises(UpstreamLoginError) as error:
        await resolve_upstream_user(load_oauth_server_config(), UpstreamTokens("upstream-access-token", _id_token()))

    assert error.value.retryable is False


@pytest.mark.parametrize("subject", ["user\ud800", "s" * 400], ids=["broken-unicode", "too-long"])
async def test_an_access_token_whose_subject_cannot_be_used_ends_the_login(
    monkeypatch: pytest.MonkeyPatch, fetched_jwks: list[str], subject: str
) -> None:
    trusted = [{"issuer": OIDC_ISSUER, "audiences": ["api"], "provider": "oidc"}]
    monkeypatch.setattr(settings, "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS", json.dumps(trusted))
    claims = {"sub": subject, f"{CLAIM_KEY_PREFIX}tenant": TENANT}
    access_token = LegacyAuth0Issuer(issuer=OIDC_ISSUER, audience="api").token(claims)

    with pytest.raises(UpstreamLoginError, match="cannot be used to connect") as error:
        await resolve_upstream_user(load_oauth_server_config(), UpstreamTokens(access_token, None))

    assert error.value.retryable is False


async def test_a_chat_only_member_cannot_connect_an_mcp_client(
    verified_token: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS", frozenset({TENANT}))
    with pytest.raises(UpstreamLoginError, match="cannot be used to connect"):
        await resolve_upstream_user(load_oauth_server_config(), UpstreamTokens("upstream-access-token", _id_token()))
