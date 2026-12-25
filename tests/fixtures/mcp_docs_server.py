"""An in-process MCP documentation server and the routed network that reaches it.

Endpoint validation requires a public HTTPS host, so ``McpNetwork`` accepts the fixture host and routes the MCP
client's HTTP traffic to in-process ASGI apps, recording every request.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from typing import Any

import httpx2 as httpx
from mcp.server import MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
import mcp_types as mcp_types
import pytest

from agentflow_core.mcp import client as mcp_client_module
from tests.fixtures.mcp_wire import RecordingTransport, route_mcp_client_to

MEMORY_DOC = "# Memory\n\nNotion pages can store durable notes."


HANDBOOK_DOC = "Handbook section.\n" * 1200


LOGO_BYTES = b"\x89PNG\r\n\x1a\nlogo"


NO_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)


LOGO_ICON = mcp_types.Icon(src="data:image/png;base64," + "A" * 4000, mime_type="image/png")


class DocsServer(MCPServer):
    def __init__(self, *, stateless: bool):
        super().__init__(name="docs")
        self.stateless = stateless

    def streamable_http_app(self, **kwargs):
        return super().streamable_http_app(
            stateless_http=self.stateless, json_response=True, transport_security=NO_SECURITY, **kwargs
        )


def docs_server(*, extra_pages: int = 0, stateless: bool = True) -> MCPServer:
    server = DocsServer(stateless=stateless)

    @server.resource(
        "notion://docs/memory",
        title="Memory",
        description="How durable notes work",
        mime_type="text/markdown",
        icons=[LOGO_ICON],
        meta={"ui": {"preferredFrame": "panel"}},
    )
    def memory() -> str:
        return MEMORY_DOC

    for page in range(extra_pages):
        server.resource(f"notion://docs/pages/{page:03d}", name=f"page-{page:03d}", description="Generated page " * 8)(
            lambda: "page"
        )

    @server.resource("notion://docs/handbook", mime_type="text/plain")
    def handbook() -> str:
        return HANDBOOK_DOC

    @server.resource("notion://docs/logo.png", mime_type="image/png")
    def logo() -> bytes:
        return LOGO_BYTES

    @server.resource("repo://{owner}/{name}/readme", mime_type="text/plain")
    def readme(owner: str, name: str) -> str:
        return f"README for {owner}/{name}"

    return server


class McpNetwork:
    """Routes fixture MCP hosts to in-process ASGI apps and records every HTTP request."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, protocol: str = "2026-07-28") -> None:
        self.apps: dict[str, Any] = {}
        self.requests: list[httpx.Request] = []

        async def _dispatch(scope: Any, receive: Any, send: Any) -> None:
            headers = dict(scope["headers"])
            if (
                scope["method"] == "POST"
                and protocol == "2025-11-25"
                and headers.get(b"mcp-protocol-version") == b"2026-07-28"
            ):
                body = bytearray()
                while True:
                    chunk = await receive()
                    body.extend(chunk.get("body", b""))
                    if not chunk.get("more_body", False):
                        break
                message = json.loads(body)
                response = httpx.Response(
                    400,
                    json={
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {
                            "code": mcp_types.UNSUPPORTED_PROTOCOL_VERSION,
                            "message": "Legacy fixture",
                            "data": {"supported": ["2025-11-25"]},
                        },
                    },
                )
                await send(
                    {"type": "http.response.start", "status": 400, "headers": [(b"content-type", b"application/json")]}
                )
                await send({"type": "http.response.body", "body": response.content})
                return
            host = headers[b"host"].decode()
            await self.apps[host](scope, receive, send)

        async def _fixture_host_is_public(url: str) -> str:
            return url

        route_mcp_client_to(monkeypatch, RecordingTransport(httpx.ASGITransport(app=_dispatch), self.requests))
        monkeypatch.setattr(mcp_client_module, "assert_url_fetch_allowed", _fixture_host_is_public)

    def sent_methods(self) -> list[str]:
        methods = []
        for request in self.requests:
            if request.method == "POST":
                message = httpx.Response(200, content=request.content).json()
                if isinstance(message, dict) and "method" in message:
                    methods.append(message["method"])
        return methods


@asynccontextmanager
async def running(*managers: StreamableHTTPSessionManager) -> AsyncIterator[None]:
    if not managers:
        yield
        return
    async with managers[0].run(), running(*managers[1:]):
        yield
