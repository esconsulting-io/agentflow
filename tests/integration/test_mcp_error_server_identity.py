"""MCP tool errors name the server they came from.

Servers and credentials live in the session tenant database. The MCP server itself is an in-process ASGI app
reached through the client's HTTP factory, so a rejected credential is a real HTTP 401 from the server.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
import os
from typing import Any
import uuid

import httpx
import pytest

from framework.context.tool_context import clear_context, set_tenant_context
from framework.database.connection import set_current_tenant
from framework.execution.runtime_context import RuntimeContext
from framework.mcp import client as mcp_client_module
from framework.mcp.models import McpServerRecord
from framework.mcp.runtime_tool import McpTool
from framework.mcp.service import McpService
from framework.models.executable import Event, EventType
from framework.tools.runtime_context import build_tool_runtime_context
from framework.utils.encryption import get_encryption_service
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "contoso")
TENANT_TOKEN = "tenant-static-token-7f3a"
USER_ID = canonical_test_user_id("mcp-error-identity")


async def _reject_every_request(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """An MCP endpoint that answers every request with HTTP 401."""
    assert scope["type"] == "http"
    await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": b'{"error": "invalid_token"}'})


@pytest.fixture(autouse=True)
def _tenant_request_context(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    clear_context()
    set_current_tenant(TENANT)
    set_tenant_context(TENANT)
    try:
        yield
    finally:
        clear_context()
        set_current_tenant(None)
        get_encryption_service.cache_clear()


@pytest.fixture
def rejecting_network(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Route every MCP request to ``_reject_every_request`` and record it."""
    requests: list[httpx.Request] = []

    async def _record(request: httpx.Request) -> None:
        requests.append(request)

    def _http_client(*, headers: dict[str, str] | None, timeout: httpx.Timeout) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_reject_every_request),
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
            event_hooks={"request": [_record]},
        )

    async def _fixture_host_is_public(url: str) -> str:
        return url

    monkeypatch.setattr(mcp_client_module, "_create_mcp_http_client", _http_client)
    monkeypatch.setattr(mcp_client_module, "assert_url_fetch_allowed", _fixture_host_is_public)
    return requests


@asynccontextmanager
async def _server(*, auth_type: str) -> AsyncIterator[McpServerRecord]:
    suffix = uuid.uuid4().hex[:8]
    scope = "user" if auth_type == "oauth" else "tenant"
    server = await McpService.create_server(
        name=f"identity_{suffix}",
        display_name=f"Identity Docs {suffix}",
        endpoint_url=f"https://identity-{suffix}.example.com/mcp",
        auth_type=auth_type,
        allowed_credential_scopes=(scope,),
        default_credential_scope=scope,
    )
    try:
        yield server
    finally:
        await McpService.delete_server(server.id)


def _tool(server: McpServerRecord) -> McpTool:
    return McpTool(
        name=f"mcp_{server.name}_search",
        label="Search Identity Docs",
        description="Search",
        require_approval=False,
        mcp_config={
            "server_id": server.id,
            "remote_tool_name": "search",
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
            "output_schema": None,
            "tool_digest": "a" * 64,
            "credential_scope_policy": "tenant_required",
            "catalog_status": "active",
        },
    )


async def _error(tool: McpTool, *, interactive: bool = False) -> dict[str, Any]:
    runtime = build_tool_runtime_context(
        call_id=f"mcp_identity_{uuid.uuid4().hex[:12]}",
        tenant_id=TENANT,
        user_id=USER_ID,
        request_context=RuntimeContext(memory_enabled=True, interactive_client=interactive),
    )
    events: list[Event] = [event async for event in tool.run(input={}, runtime=runtime)]
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1, [event.type for event in events]
    return errors[0]


def _identity(server: McpServerRecord) -> dict[str, str]:
    return {"server_id": server.id, "server_name": server.name, "server_display_name": server.display_name}


async def test_missing_tenant_credential_names_the_server(rejecting_network: list[httpx.Request]) -> None:
    """Fails when a static-header server without a tenant credential is reported without the server an admin must
    configure, or when the server is contacted anyway."""
    async with _server(auth_type="static_headers") as server:
        error = await _error(_tool(server))

    assert error["error_type"] == "MCP_EXECUTION_ERROR"
    assert error["error_info"]["details"] == _identity(server)
    assert error["error_info"]["tool_display_name"] == "Search Identity Docs"
    assert rejecting_network == []


async def test_rejected_tenant_credential_names_the_server_without_leaking_it(
    rejecting_network: list[httpx.Request],
) -> None:
    """Fails when an HTTP 401 from the server is reported without the server's identity or echoes the credential."""
    async with _server(auth_type="static_headers") as server:
        await McpService.upsert_credential(
            server_id=server.id,
            credential_scope="tenant",
            user_id=None,
            auth_type="static_headers",
            payload={"headers": {"Authorization": f"Bearer {TENANT_TOKEN}"}},
            background_safe=True,
        )
        error = await _error(_tool(server))

    assert error["error_type"] == "MCP_EXECUTION_ERROR"
    assert "rejected the configured credentials" in error["error_message"]
    assert error["error_info"]["details"] == _identity(server)
    assert rejecting_network, "the server was never contacted"
    assert rejecting_network[0].headers["Authorization"] == f"Bearer {TENANT_TOKEN}"
    assert TENANT_TOKEN not in json.dumps(error)


async def test_missing_user_connection_names_the_server(rejecting_network: list[httpx.Request]) -> None:
    """Fails when an OAuth server the user has not connected is reported without the server to connect."""
    async with _server(auth_type="oauth") as server:
        error = await _error(_tool(server), interactive=True)

    assert error["error_type"] == "MCP_AUTH_REQUIRED"
    assert error["error_info"]["details"] == {
        "auth_type": "oauth",
        "credential_scope": "user",
        "reason": "missing_credential",
        "resume_safe": True,
        **_identity(server),
    }
    assert rejecting_network == []
