"""Client identification: redirect URI policy and the SSRF guards on Client ID Metadata Document fetches."""

from __future__ import annotations

import json

import httpx
import pytest

from agentflow_core.app.mcp_server.oauth import clients
from agentflow_core.app.mcp_server.oauth.clients import (
    CLAUDE_CODE_CLIENT_ID,
    ClientError,
    redirect_uri_allowed_by_policy,
    redirect_uri_matches_registration,
    resolve_client,
)
from tests.unit.app.mcp_server.agent_mcp_oauth_support import CLAUDE_CALLBACK

ALLOWED = frozenset({CLAUDE_CALLBACK})
CLAUDE_CODE_DOC = {
    "client_id": CLAUDE_CODE_CLIENT_ID,
    "client_name": "Claude Code",
    "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
    "token_endpoint_auth_method": "none",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
}


def test_loopback_redirect_matches_registration_on_any_port_but_only_on_the_registered_path() -> None:
    registered = tuple(CLAUDE_CODE_DOC["redirect_uris"])

    assert redirect_uri_matches_registration("http://localhost:53682/callback", registered)
    assert redirect_uri_matches_registration("http://127.0.0.1:9/callback", registered)
    assert not redirect_uri_matches_registration("http://localhost:53682/other", registered)
    assert not redirect_uri_matches_registration("https://localhost:53682/callback", registered)
    assert not redirect_uri_matches_registration("http://localhost.evil.test:80/callback", registered)


def test_non_loopback_redirect_must_be_an_exact_allowed_uri() -> None:
    assert redirect_uri_allowed_by_policy(CLAUDE_CALLBACK, ALLOWED)
    assert not redirect_uri_allowed_by_policy(CLAUDE_CALLBACK + "?x=1", ALLOWED)
    assert not redirect_uri_allowed_by_policy("https://evil.test/api/mcp/auth_callback", ALLOWED)


class _Fetcher:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, addresses: list[str], response: httpx.Response) -> None:
        self.requests: list[httpx.Request] = []
        self.resolved: list[str] = []

        async def resolve(hostname: str) -> list[str]:
            self.resolved.append(hostname)
            return addresses

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return response

        monkeypatch.setattr(clients, "resolve_host", resolve)
        monkeypatch.setattr(clients, "cimd_transport", httpx.MockTransport(handler))


async def test_cimd_client_is_fetched_over_a_connection_pinned_to_the_vetted_address(monkeypatch) -> None:
    fetcher = _Fetcher(monkeypatch, addresses=["160.79.104.10"], response=httpx.Response(200, json=CLAUDE_CODE_DOC))

    client = await resolve_client(CLAUDE_CODE_CLIENT_ID, allowed_redirect_uris=ALLOWED)

    assert (client.kind, client.client_name, client.redirect_uris) == (
        "cimd",
        "Claude Code",
        ("http://localhost/callback", "http://127.0.0.1/callback"),
    )
    [request] = fetcher.requests
    assert str(request.url) == "https://160.79.104.10/oauth/claude-code-client-metadata"
    assert request.headers["host"] == "claude.ai"
    assert request.extensions["sni_hostname"] == "claude.ai"


async def test_cimd_keeps_only_the_callbacks_permitted_by_the_current_policy(monkeypatch) -> None:
    client_id = "https://cursor.com/oauth/mcp-client.json"
    web = "https://grok.com/connectors-oauth-exchange-code/"
    loopbacks = ["http://localhost:8787/callback", "http://127.0.0.1:8787/callback"]
    document = {
        "client_id": client_id,
        "client_name": "Cursor",
        "redirect_uris": [
            "https://www.cursor.com/agents/mcp/oauth/callback",
            "https://www.cursor.com/bot/mcp/oauth/callback",
            web,
            *loopbacks,
        ],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    _Fetcher(monkeypatch, addresses=["160.79.104.10"], response=httpx.Response(200, json=document))

    allowed = await resolve_client(client_id, allowed_redirect_uris=frozenset({web}))
    assert allowed.redirect_uris == (web, *loopbacks)
    restricted = await resolve_client(client_id, allowed_redirect_uris=frozenset())
    assert restricted.redirect_uris == tuple(loopbacks)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.7", "169.254.169.254", "::1", "::ffff:10.0.0.7", "fd00::1"])
async def test_cimd_fetch_refuses_hosts_that_resolve_to_non_public_addresses(monkeypatch, address: str) -> None:
    fetcher = _Fetcher(monkeypatch, addresses=["160.79.104.10", address], response=httpx.Response(200))

    with pytest.raises(ClientError, match="not publicly routable"):
        await resolve_client("https://client.example.test/metadata.json", allowed_redirect_uris=ALLOWED)
    assert fetcher.requests == []


@pytest.mark.parametrize(
    "client_id",
    [
        "https://10.0.0.7/metadata.json",
        "https://client.example.test:8443/metadata.json",
        "https://user@client.example.test/metadata.json",
        "https://client.example.test/",
    ],
)
async def test_cimd_urls_outside_the_fetch_contract_are_refused_without_network_access(
    monkeypatch, client_id: str
) -> None:
    fetcher = _Fetcher(monkeypatch, addresses=["160.79.104.10"], response=httpx.Response(200))

    with pytest.raises(ClientError):
        await resolve_client(client_id, allowed_redirect_uris=ALLOWED)
    assert fetcher.resolved == []
    assert fetcher.requests == []


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(200, json={**CLAUDE_CODE_DOC, "client_id": "https://other.test/doc"}), "does not match"),
        (httpx.Response(302, headers={"Location": "http://169.254.169.254/"}), "could not be retrieved"),
        (httpx.Response(200, content=b" " * (clients.CIMD_MAX_BYTES + 1)), "too large"),
        (
            httpx.Response(
                200, content=json.dumps({**CLAUDE_CODE_DOC, "redirect_uris": ["https://evil.test/cb"]}).encode()
            ),
            "not acceptable",
        ),
    ],
)
async def test_cimd_documents_that_break_the_contract_are_refused(monkeypatch, response, message: str) -> None:
    _Fetcher(monkeypatch, addresses=["160.79.104.10"], response=response)

    with pytest.raises(ClientError, match=message):
        await resolve_client(CLAUDE_CODE_CLIENT_ID, allowed_redirect_uris=ALLOWED)
