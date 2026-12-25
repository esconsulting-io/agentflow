"""Actual dual-era SDK HTTP fixture shared by wire and persisted import regressions."""

from contextlib import asynccontextmanager
import json

import httpx2
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
import mcp_types as types

from agentflow_core.mcp import client as client_module


class RecordingTransport(httpx2.AsyncBaseTransport):
    """Hands every request to ``inner``, appending it to ``requests`` first when a list is given."""

    def __init__(self, inner: httpx2.AsyncBaseTransport, requests: list[httpx2.Request] | None = None) -> None:
        self.inner = inner
        self.requests = requests

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.requests is not None:
            self.requests.append(request)
        return await self.inner.handle_async_request(request)


def route_mcp_client_to(monkeypatch, transport: httpx2.AsyncBaseTransport) -> None:
    """Serve every MCP client connection through ``transport`` instead of the public network.

    The client still builds its own HTTP client (headers, timeouts, no redirects); only the
    socket-level transport it asks for is replaced.
    """
    monkeypatch.setattr(client_module, "public_http2_transport", lambda: transport)


SCHEMA = {
    "type": "object",
    "properties": {"account": {"type": "string", "x-mcp-header": "Account"}},
    "required": ["account"],
    "additionalProperties": False,
}


@asynccontextmanager
async def wire(monkeypatch, *, version="2026-07-28", schema=SCHEMA, intercept=None, list_handler=None, stateless=True):
    calls = []
    requests = []

    async def list_tools(ctx, params):
        return types.ListToolsResult(
            tools=[types.Tool(name="read", description="Read account", input_schema=schema)],
            ttl_ms=5000,
            cache_scope="private",
        )

    async def call_tool(ctx, params):
        calls.append(params.arguments)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="completed")],
            structured_content={"account": params.arguments["account"]},
        )

    server = Server(
        "wire",
        version="1",
        on_list_tools=list_handler or list_tools,
        on_call_tool=call_tool,
        get_tool_input_schema=lambda _name: schema,
    )
    manager = StreamableHTTPSessionManager(
        server,
        stateless=stateless,
        json_response=True,
        security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    async def app(scope, receive, send):
        await manager.handle_request(scope, receive, send)

    async def remote(request):
        payload = json.loads(request.content) if request.method == "POST" else {}
        requests.append((request, payload))
        if intercept is not None and (response := await intercept(request, payload)) is not None:
            return response
        if version == "2025-11-25" and payload.get("method") == "server/discover":
            return httpx2.Response(
                200,
                json={"jsonrpc": "2.0", "id": payload["id"], "error": {"code": -32601, "message": "Method not found"}},
            )
        return await httpx2.ASGITransport(app=app).handle_async_request(request)

    monkeypatch.setattr(client_module, "assert_url_fetch_allowed", lambda url: _identity(url))
    route_mcp_client_to(monkeypatch, httpx2.MockTransport(remote))
    async with manager.run():
        yield client_module.StreamableHttpMcpClient(read_timeout_seconds=2), calls, requests


async def _identity(value):
    return value
