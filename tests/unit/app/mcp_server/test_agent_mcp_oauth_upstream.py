"""The Auth0 login handoff: which identity a grant is issued to, and where its display profile comes from."""

from __future__ import annotations

from typing import Any

import jwt
import pytest

from app.mcp_server.oauth.config import load_oauth_server_config
from app.mcp_server.oauth.upstream import Auth0Tokens, UpstreamLoginError, resolve_upstream_user
from app.middleware.auth import principals as auth_principals, routing as auth_routing
from config.settings import settings
from framework.identity.principal import AuthenticatedPrincipal
from framework.utils.principal_ref import PrincipalRef
from tests.unit.app.mcp_server.agent_mcp_oauth_support import AUTH0_ISSUER, TENANT

SUBJECT = "google-oauth2|1234567890"


def _id_token(**overrides: Any) -> str:
    claims = {"iss": AUTH0_ISSUER, "aud": "auth0-client", "sub": SUBJECT, "email": "pat@acme.test", "name": "Pat"}
    claims.update(overrides)
    return jwt.encode(claims, "unrelated-key-the-server-never-checks", algorithm="HS256")


@pytest.fixture
def auth0_user(monkeypatch: pytest.MonkeyPatch) -> None:
    async def verify(_request: Any, token: str, *, purpose: str) -> tuple[str, dict[str, Any]]:
        assert (token, purpose) == ("auth0-access-token", "user")
        return "user", {"sub": SUBJECT, "permissions": ["chat:use"]}

    async def build(claims: dict[str, Any], *, raw_token: str, request: Any) -> AuthenticatedPrincipal:
        # Like the real builder: the identity is (provider, issuer, raw subject), and an access token carries no email.
        identity = PrincipalRef(provider="auth0", issuer=AUTH0_ISSUER, subject=claims["sub"], kind="human")
        return AuthenticatedPrincipal(identity=identity, tenant_name=TENANT, email=None, name=None)

    monkeypatch.setattr(auth_routing, "verify_token_for_request", verify)
    monkeypatch.setattr("app.mcp_server.oauth.upstream.verify_token_for_request", verify)
    monkeypatch.setattr(auth_principals, "build_user_principal", build)
    monkeypatch.setattr("app.mcp_server.oauth.upstream.build_user_principal", build)


async def test_grant_subject_is_the_raw_auth0_subject_so_mcp_and_rest_share_one_identity(auth0_user: None) -> None:
    user = await resolve_upstream_user(load_oauth_server_config(), Auth0Tokens("auth0-access-token", _id_token()))

    # The MCP route rebuilds the principal from ``sub``; a canonical ``afp:`` id here would be wrapped a second time
    # and give the user a different identity (and different KB ownership) over MCP than over REST.
    assert user.subject == SUBJECT
    assert not user.subject.startswith("afp:")
    assert (user.tenant, user.email, user.name, user.permissions) == (TENANT, "pat@acme.test", "Pat", ("chat:use",))


@pytest.mark.parametrize(
    "id_token",
    [
        None,
        _id_token(iss="https://evil.test/"),
        _id_token(aud="another-client"),
        _id_token(sub="google-oauth2|someone-else"),
        "not-a-jwt",
    ],
)
async def test_profile_ignores_id_tokens_that_are_not_for_this_login(auth0_user: None, id_token: str | None) -> None:
    user = await resolve_upstream_user(load_oauth_server_config(), Auth0Tokens("auth0-access-token", id_token))

    assert (user.subject, user.email, user.name) == (SUBJECT, None, None)


async def test_a_chat_only_member_cannot_connect_an_mcp_client(
    auth0_user: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS", frozenset({TENANT}))
    with pytest.raises(UpstreamLoginError, match="cannot be used to connect"):
        await resolve_upstream_user(load_oauth_server_config(), Auth0Tokens("auth0-access-token", _id_token()))
