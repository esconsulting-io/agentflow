"""MCP's socket destination must remain public after preflight DNS validation."""

import socket
import ssl
from unittest.mock import AsyncMock

import httpcore
import httpcore2
from httpcore2._backends.anyio import AnyIOBackend as AnyIOBackend2
import httpx
import httpx2
import pytest

from agentflow_core.mcp import client as mcp_client, oauth_flow
from agentflow_core.security import url_safety


def _addresses(address: str):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]


@pytest.mark.parametrize("kind", ["mcp", "oauth"])
async def test_rebinding_after_preflight_never_contacts_a_private_address(monkeypatch, kind):
    lookups = iter(["93.184.216.34", "127.0.0.1"])
    monkeypatch.setattr(url_safety.socket, "getaddrinfo", lambda *_args, **_kwargs: _addresses(next(lookups)))
    connect = AsyncMock(side_effect=AssertionError("Socket was dialed before public-address validation"))
    backend = AnyIOBackend2 if kind == "mcp" else httpcore.AnyIOBackend
    http = httpx2 if kind == "mcp" else httpx
    monkeypatch.setattr(backend, "connect_tcp", connect)
    endpoint = await mcp_client._resolve_public_mcp_endpoint("https://mcp.example.com/mcp")
    client = (
        mcp_client._create_mcp_http_client(headers=None, timeout=http.Timeout(5))
        if kind == "mcp"
        else oauth_flow._http_client()
    )

    async with client:
        with pytest.raises(http.ConnectError, match="non-public address"):
            await client.get(endpoint)

    connect.assert_not_awaited()


@pytest.mark.parametrize("kind", ["mcp", "oauth"])
async def test_public_connection_preserves_host_tls_identity_and_origin_isolation(monkeypatch, kind):
    core = httpcore2 if kind == "mcp" else httpcore
    backend = AnyIOBackend2 if kind == "mcp" else httpcore.AnyIOBackend
    http = httpx2 if kind == "mcp" else httpx
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setattr(url_safety.socket, "getaddrinfo", lambda *_args, **_kwargs: _addresses("93.184.216.34"))
    destinations = []
    tls_names = []
    requests = []

    class Stream(core.AsyncMockStream):
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            assert ssl_context.verify_mode == ssl.CERT_REQUIRED
            assert ssl_context.check_hostname is True
            tls_names.append(server_hostname)
            return self

        async def write(self, buffer, timeout=None):
            requests.append(buffer)

    async def connect(_self, host, port, **_kwargs):
        destinations.append((host, port))
        return Stream([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"])

    monkeypatch.setattr(backend, "connect_tcp", connect)
    client = (
        mcp_client._create_mcp_http_client(headers={"Authorization": "Bearer test"}, timeout=http.Timeout(5))
        if kind == "mcp"
        else oauth_flow._http_client()
    )
    async with client:
        for host in ("first.example.com", "second.example.com"):
            response = await client.get(f"https://{host}/mcp?key=value")
            assert response.status_code == 200
            assert response.text == "ok"
            assert response.url.host == host

    assert destinations == [("93.184.216.34", 443), ("93.184.216.34", 443)]
    assert tls_names == ["first.example.com", "second.example.com"]
    assert all(f"Host: {host}\r\n".encode() in b"".join(requests) for host in tls_names)
    assert b"GET /mcp?key=value HTTP/1.1\r\n" in b"".join(requests)
