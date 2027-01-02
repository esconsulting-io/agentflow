"""Agent MCP access tokens and opaque codes/refresh tokens: what a forged or misdirected credential cannot do."""

from __future__ import annotations

import time

import jwt
import pytest

from agentflow_core.agent_mcp.tokens import (
    McpTokenError,
    agent_mcp_token_secret,
    mint_access_token,
    new_opaque_token,
    opaque_token_tenant,
    verify_access_token,
)
from agentflow_core.app.mcp_server.oauth.tickets import sign_ticket
from tests.unit.app.mcp_server.agent_mcp_oauth_support import BASE_URL, OTHER_PUBLIC_ID, PUBLIC_ID, RESOURCE, TENANT


def _mint(resource: str = RESOURCE) -> str:
    token, _ = mint_access_token(
        resource=resource,
        subject="auth0|user-1",
        tenant=TENANT,
        public_id=PUBLIC_ID,
        grant_id="grant-1",
        client_id="client-1",
        scope="agentflow:mcp",
        email="user@acme.test",
        name="User One",
        permissions=("agents:read",),
        login_issuer="https://idp.example.test/realms/acme",
    )
    return token


def test_access_token_round_trips_identity_snapshot_for_its_resource() -> None:
    claims = verify_access_token(_mint(), resource=RESOURCE)

    assert (claims.subject, claims.tenant, claims.public_id, claims.grant_id, claims.client_id) == (
        "auth0|user-1",
        TENANT,
        PUBLIC_ID,
        "grant-1",
        "client-1",
    )
    assert claims.scopes == frozenset({"agentflow:mcp"})
    assert claims.permissions == ("agents:read",)
    assert (claims.email, claims.name) == ("user@acme.test", "User One")
    assert claims.login_issuer == "https://idp.example.test/realms/acme"


def _resigned(*, claims_update: dict | None = None, typ: str = "at+jwt") -> str:
    claims = jwt.decode(_mint(), options={"verify_signature": False})
    claims.update(claims_update or {})
    headers = {"typ": typ}
    return jwt.encode(claims, agent_mcp_token_secret(), algorithm="HS256", headers=headers)


@pytest.mark.parametrize(
    "token_factory",
    [
        pytest.param(lambda: _mint(resource=f"https://api.agentflow.test/mcp/x/{OTHER_PUBLIC_ID}"), id="other-aud"),
        pytest.param(lambda: _resigned(typ="JWT"), id="wrong-typ"),
        pytest.param(lambda: _resigned(claims_update={"iss": "https://evil.test"}), id="wrong-iss"),
        pytest.param(lambda: _resigned(claims_update={"exp": int(time.time()) - 5}), id="expired"),
        pytest.param(lambda: _resigned(claims_update={"tenant": "Acme"}), id="non-canonical-tenant"),
        pytest.param(
            lambda: sign_ticket("consent", {"aud": RESOURCE, "sub": "x"}, ttl_seconds=60), id="consent-ticket"
        ),
    ],
)
def test_access_token_verification_rejects_misdirected_or_forged_tokens(token_factory) -> None:
    with pytest.raises(McpTokenError):
        verify_access_token(token_factory(), resource=RESOURCE)


def test_opaque_token_routes_only_to_the_tenant_it_was_minted_for() -> None:
    token = new_opaque_token(TENANT)
    _, _, body = token.partition(".")

    assert opaque_token_tenant(token) == TENANT
    # Swapping the routing prefix must not let a caller steer the token endpoint at another tenant database.
    assert opaque_token_tenant(f"globex.{body}") is None
    assert opaque_token_tenant(TENANT + ".short") is None


@pytest.mark.parametrize(
    ("public_id", "login_issuer"),
    [(None, None), (None, ""), (PUBLIC_ID, "https://idp.example.test/realms/acme")],
)
def test_inbox_tokens_require_an_explicit_login_issuer_and_no_agent(
    public_id: str | None, login_issuer: str | None
) -> None:
    resource = f"{BASE_URL}/mcp/inbox"
    token = _resigned(
        claims_update={
            "aud": resource,
            "scope": "agentflow:inbox",
            "mcp_public_id": public_id,
            "mcp_login_issuer": login_issuer,
        }
    )
    with pytest.raises(McpTokenError):
        verify_access_token(token, resource=resource)
