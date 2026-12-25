"""Frozen pre-extraction state bytes and authenticated HTTP grant requests."""

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import SecretStr
import pytest

from agentflow_core.config.settings import settings
from agentflow_core.connections.oauth_broker import tenant_from_connection_state
from agentflow_core.mcp.oauth_flow import tenant_from_direct_callback_state
from agentflow_core.oauth.protocol import OAuthClient, PKCEParameters, build_authorization_url


@pytest.mark.parametrize(
    "family,state",
    [
        ("mcp", "legacy-tenant.old-nonce.3D_K7UdO3glm8mJVaBjH7Ab-vP33pgPQZr0UZrcD6cU"),
        ("fallback", "legacy-tenant.old-nonce.xVPU4_JMfdKs0LhefV9YnnPgXu1DC6v79DyzQgdwQ0A"),
        (
            "connections",
            "legacy-tenant.old-nonce.BQHkvdM122AJve9T6jhsbFamyGXzSWLMbdN678pA4GY.-ym7yQVVQjfQfhA0K2ivI8QTlWDZyU-jvhVNLaQHjS0",
        ),
    ],
)
def test_existing_state_signatures_survive_protocol_extraction(monkeypatch, family, state):
    monkeypatch.setenv("ENCRYPTION_KEY", "e" * 64)
    monkeypatch.setattr(settings, "CONNECTIONS_OAUTH_STATE_SIGNING_SECRET", SecretStr("connection-fixed-secret"))
    if family == "fallback":
        monkeypatch.delenv("MCP_OAUTH_STATE_SIGNING_SECRET", raising=False)
    else:
        monkeypatch.setenv("MCP_OAUTH_STATE_SIGNING_SECRET", "mcp-fixed-secret")
    parser = tenant_from_connection_state if family == "connections" else tenant_from_direct_callback_state
    other = tenant_from_direct_callback_state if family == "connections" else tenant_from_connection_state
    assert parser(state) == "legacy-tenant"
    assert other(state) is None
    assert parser(state.rsplit(".", 1)[0] + ".é") is None
    assert parser(state.replace("legacy-tenant", "other-tenant")) is None


@pytest.mark.parametrize(
    "auth_method,request_format", [("client_secret_basic", "form"), ("client_secret_post", "json"), ("none", "form")]
)
async def test_shared_client_authenticates_exchange_refresh_and_revocation(auth_method, request_format):
    requests = []

    def provider(request):
        if request_format == "json":
            body = json.loads(request.content)
            assert request.headers["content-type"] == "application/json"
        else:
            body = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
            assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        if auth_method == "client_secret_basic":
            assert request.headers["authorization"] == "Basic " + base64.b64encode(b"client:secret").decode()
            assert "client_id" not in body and "client_secret" not in body
        else:
            assert body["client_id"] == "client"
            assert "authorization" not in request.headers
            assert body.get("client_secret") == ("secret" if auth_method == "client_secret_post" else None)
        requests.append(body)
        return httpx.Response(200, json={"access_token": "new-access", "token_type": "Bearer"})

    client = OAuthClient("client", "secret" if auth_method != "none" else None, auth_method, request_format)
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
        await client.exchange_code(
            http,
            "https://provider.example/token",
            code="one-use-code",
            redirect_uri="https://app.example/callback",
            code_verifier="pkce-verifier",
            resource="https://resource.example/mcp",
        )
        await client.refresh(
            http, "https://provider.example/token", refresh_token="old-refresh", resource="https://resource.example/mcp"
        )
        await client.revoke(
            http, "https://provider.example/revoke", token="old-refresh", token_type_hint="refresh_token"
        )
    assert (
        requests[0].items()
        >= {
            "grant_type": "authorization_code",
            "code": "one-use-code",
            "code_verifier": "pkce-verifier",
            "redirect_uri": "https://app.example/callback",
            "resource": "https://resource.example/mcp",
        }.items()
    )
    assert (
        requests[1].items()
        >= {
            "grant_type": "refresh_token",
            "refresh_token": "old-refresh",
            "resource": "https://resource.example/mcp",
        }.items()
    )
    assert requests[2].items() >= {"token": "old-refresh", "token_type_hint": "refresh_token"}.items()
    assert "code" not in requests[1] and "code_verifier" not in requests[1]
    assert "resource" not in requests[2] and "grant_type" not in requests[2]


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://provider.example/authorize",
        "https://provider.example/authorize?audience=api",
        "https://provider.example/authorize?",
    ],
)
def test_authorization_url_preserves_provider_query_and_binds_pkce(endpoint):
    pkce = PKCEParameters.generate()
    result = build_authorization_url(
        endpoint,
        client_id="client",
        redirect_uri="https://app.example/callback",
        state="signed-state",
        pkce=pkce,
        scope="read",
        resource="https://resource.example/mcp",
    )
    query = parse_qs(urlsplit(result).query)
    assert query["state"] == ["signed-state"] and query["scope"] == ["read"]
    assert query["resource"] == ["https://resource.example/mcp"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == [
        base64.urlsafe_b64encode(hashlib.sha256(pkce.code_verifier.encode()).digest()).decode().rstrip("=")
    ]
    assert query.get("audience") == (["api"] if "audience" in endpoint else None)
