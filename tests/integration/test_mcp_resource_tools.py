"""MCP resource tools against a real Streamable HTTP MCP server and tenant database.

Server and tool rows are real tenant records, the tools run through ``Tool.run``,
and the MCP SDK client talks the real protocol to an in-process MCP SDK server.
Only the network hop is redirected: endpoint validation requires a public HTTPS
host, so the SSRF resolver accepts the fixture host and the HTTP client routes it
to the server's ASGI app.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import os
from typing import Any
import uuid

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
import mcp.types as mcp_types
import pytest

from framework.context.tool_context import clear_context, set_auth_principal, set_tenant_context, set_tools
from framework.database.connection import set_current_tenant
from framework.mcp import client as mcp_client_module
from framework.mcp.service import McpService
from framework.models.executable import Event, EventType
from framework.services.tool_service import ToolService
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tools.mcp.resource_tools import list_mcp_resources, read_mcp_resource

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "syncly")
TENANT_HEADER = "X-AgentFlow-Tenant"
MEMORY_DOC = "# Memory\n\nNotion pages can store durable notes."
HANDBOOK_DOC = "Handbook section.\n" * 1200
LOGO_BYTES = b"\x89PNG\r\n\x1a\nlogo"
NO_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)


LOGO_ICON = mcp_types.Icon(src="data:image/png;base64," + "A" * 4000, mimeType="image/png")


def _docs_server(*, extra_pages: int = 0) -> FastMCP:
    server = FastMCP(name="docs", stateless_http=True, json_response=True, transport_security=NO_SECURITY)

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


def _tools_only_manager() -> StreamableHTTPSessionManager:
    server: Server = Server("tools-only")

    @server.list_tools()
    async def _list_tools() -> list[mcp_types.Tool]:
        return []

    return StreamableHTTPSessionManager(app=server, stateless=True, json_response=True, security_settings=NO_SECURITY)


class _McpNetwork:
    """Routes fixture MCP hosts to in-process ASGI apps and records every HTTP request."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.apps: dict[str, Any] = {}
        self.requests: list[httpx.Request] = []

        async def _dispatch(scope: Any, receive: Any, send: Any) -> None:
            host = dict(scope["headers"])[b"host"].decode()
            await self.apps[host](scope, receive, send)

        async def _record(request: httpx.Request) -> None:
            self.requests.append(request)

        def _http_client(*, headers: dict[str, str] | None, timeout: httpx.Timeout) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=httpx.ASGITransport(app=_dispatch),
                headers=headers,
                timeout=timeout,
                follow_redirects=False,
                event_hooks={"request": [_record]},
            )

        async def _fixture_host_is_public(url: str) -> str:
            return url

        monkeypatch.setattr(mcp_client_module, "_create_mcp_http_client", _http_client)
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
async def _connected_servers(network: _McpNetwork, apps: dict[str, Any]) -> AsyncIterator[dict[str, str]]:
    """Create one active server plus one imported tool per app; yield server name -> tool name."""
    suffix = uuid.uuid4().hex[:8]
    created: list[str] = []
    tool_names: dict[str, str] = {}
    try:
        for base_name, app in apps.items():
            name = f"{base_name}_{suffix}"
            host = f"{name.replace('_', '-')}.example.com"
            server = await McpService.create_server(
                name=name,
                display_name=name,
                endpoint_url=f"https://{host}/mcp",
                tenant_context_header=TENANT_HEADER,
            )
            created.append(server.id)
            network.apps[host] = app
            imported = await ToolService.create_mcp_tool(
                user_id=canonical_test_user_id("svc|mcp-resources", kind="service"),
                name=f"mcp_{name}_search",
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
            # Imports start disabled; an administrator enables the tools an agent may use.
            await ToolService.set_tool_available(imported.id, True)
            tool_names[name] = imported.name
        yield tool_names
    finally:
        for server_id in created:
            await McpService.delete_server(server_id)


@asynccontextmanager
async def _running(*managers: StreamableHTTPSessionManager) -> AsyncIterator[None]:
    if not managers:
        yield
        return
    async with managers[0].run(), _running(*managers[1:]):
        yield


async def _run(
    tool_function: Any, arguments: dict[str, Any], *, conversation_id: str | None = None, agent_id: str | None = None
) -> Event:
    call_id = f"mcp_resource_{uuid.uuid4().hex[:12]}"
    async with asyncio.timeout(30):
        events = [
            event
            async for event in tool_function.tool_instance.run(
                input=arguments,
                conversation_id=conversation_id,
                runtime=build_tool_runtime_context(
                    call_id=call_id,
                    conversation_id=conversation_id,
                    tenant_id=TENANT,
                    agent_id=agent_id,
                    user_id=canonical_test_user_id("mcp-resource-reader"),
                ),
                stream=True,
                verbose=True,
            )
        ]
    return events[-1]


def _result(event: Event) -> Any:
    assert event.type is EventType.END, event.content
    return event.content["result"]


def _error_type(event: Event) -> str:
    assert event.type is EventType.ERROR, event.content
    return event.content["error_type"]


@pytest.fixture(autouse=True)
def _tenant_request_context():
    clear_context()
    set_current_tenant(TENANT)
    set_tenant_context(TENANT)
    try:
        yield
    finally:
        clear_context()
        set_current_tenant(None)


@pytest.mark.asyncio
async def test_connected_server_lists_resources_and_templates_and_reads_exact_uris(monkeypatch) -> None:
    docs = _docs_server()
    network = _McpNetwork(monkeypatch)
    async with (
        _connected_servers(network, {"docs": docs.streamable_http_app()}) as tools,
        _running(docs.session_manager),
    ):
        [(server, tool_name)] = tools.items()
        set_tools({tool_name, "load_skill"})
        resources = _result(await _run(list_mcp_resources, {"server": server}))
        templates = _result(await _run(list_mcp_resources, {"server": server, "kind": "templates"}))
        text = _result(await _run(read_mcp_resource, {"server": server, "uri": "notion://docs/memory"}))
        expanded = _result(await _run(read_mcp_resource, {"server": server, "uri": "repo://acme/widgets/readme"}))
        binary = _result(await _run(read_mcp_resource, {"server": server, "uri": "notion://docs/logo.png"}))

    assert resources["resources_supported"] is True
    assert resources["next_cursor"] is None
    assert sorted(item["uri"] for item in resources["items"]) == [
        "notion://docs/handbook",
        "notion://docs/logo.png",
        "notion://docs/memory",
    ]
    # Listings keep model-facing fields only; inline data: icons and _meta never reach the model.
    assert next(item for item in resources["items"] if item["uri"] == "notion://docs/memory") == {
        "uri": "notion://docs/memory",
        "name": "memory",
        "title": "Memory",
        "description": "How durable notes work",
        "mimeType": "text/markdown",
    }
    assert [item["uriTemplate"] for item in templates["items"]] == ["repo://{owner}/{name}/readme"]
    assert text == {
        "server": server,
        "uri": "notion://docs/memory",
        "contents": [{"uri": "notion://docs/memory", "mimeType": "text/markdown", "text": MEMORY_DOC}],
    }
    assert expanded["contents"][0]["text"] == "README for acme/widgets"
    [blob] = binary["contents"]
    assert "blob" not in blob
    assert blob["blob_omitted"] is True
    assert blob["mimeType"] == "image/png"
    assert blob["blob_base64_chars"] > 0
    # Each request authenticates through the assigned tool's stored server configuration.
    assert {request.headers[TENANT_HEADER] for request in network.requests} == {TENANT}


@pytest.mark.asyncio
@pytest.mark.parametrize("signed_denial", [False, True], ids=["unassigned", "signed-scope-denial"])
async def test_resource_tools_reach_only_servers_fronted_by_visible_tools(monkeypatch, signed_denial) -> None:
    docs = _docs_server()
    network = _McpNetwork(monkeypatch)
    apps = {"docs": docs.streamable_http_app(), "private": docs.streamable_http_app()}
    async with _connected_servers(network, apps) as tools:
        (visible_server, visible_tool), (hidden_server, hidden_tool) = sorted(tools.items())
        set_tools({visible_tool, hidden_tool} if signed_denial else {visible_tool})
        if signed_denial:
            records = await McpService.list_servers()
            server_id = next(record.id for record in records if record.name == hidden_server)
            set_auth_principal(
                authenticated_principal_fixture(
                    user_id=canonical_test_user_id("mcp-resource-reader"),
                    tenant_name=TENANT,
                    runtime_provider="external",
                    runtime_scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account"}],
                    runtime_context={
                        "effectiveConfigDetail": {
                            "resourceDecisions": [
                                {
                                    "resource_type": "mcp_server",
                                    "resource_id": server_id,
                                    "strategy": "enablement",
                                    "binding_action": "override",
                                    "enabled": False,
                                    "registered": True,
                                    "version": "v1",
                                    "scope_type": "account",
                                    "scope_id": "account",
                                }
                            ]
                        }
                    },
                )
            )
        event = await _run(read_mcp_resource, {"server": hidden_server, "uri": "notion://docs/memory"})

    assert _error_type(event) == "MCP_SERVER_NOT_CONNECTED"
    assert f"Connected servers: {visible_server}." in event.content["error_message"]
    assert network.requests == []


@pytest.mark.asyncio
async def test_read_rejects_rewritten_uri_before_contacting_server(monkeypatch) -> None:
    docs = _docs_server()
    network = _McpNetwork(monkeypatch)
    async with _connected_servers(network, {"docs": docs.streamable_http_app()}) as tools:
        [(server, tool_name)] = tools.items()
        set_tools({tool_name})
        event = await _run(read_mcp_resource, {"server": server, "uri": "NOTION://docs/memory"})

    assert _error_type(event) == "MCP_EXECUTION_ERROR"
    assert "is not canonical" in event.content["error_message"]
    assert network.requests == []


@pytest.mark.asyncio
async def test_server_without_resources_capability_reports_unsupported_without_resource_requests(
    monkeypatch,
) -> None:
    manager = _tools_only_manager()
    network = _McpNetwork(monkeypatch)
    async with _connected_servers(network, {"tools_only": manager.handle_request}) as tools, _running(manager):
        [(server, tool_name)] = tools.items()
        set_tools({tool_name})
        listed = _result(await _run(list_mcp_resources, {"server": server}))
        read_event = await _run(read_mcp_resource, {"server": server, "uri": "notion://docs/memory"})

    assert listed == {
        "server": server,
        "kind": "resources",
        "resources_supported": False,
        "query": None,
        "page_item_count": 0,
        "items": [],
        "next_cursor": None,
    }
    assert _error_type(read_event) == "MCP_EXECUTION_ERROR"
    assert "does not advertise the resources capability" in read_event.content["error_message"]
    assert "initialize" in network.sent_methods()
    assert not [method for method in network.sent_methods() if method.startswith("resources/")]


@pytest.mark.asyncio
async def test_large_resource_read_returns_the_whole_document(monkeypatch) -> None:
    docs = _docs_server()
    network = _McpNetwork(monkeypatch)
    async with (
        _connected_servers(network, {"docs": docs.streamable_http_app()}) as tools,
        _running(docs.session_manager),
    ):
        [(server, tool_name)] = tools.items()
        set_tools({tool_name})
        result = _result(await _run(read_mcp_resource, {"server": server, "uri": "notion://docs/handbook"}))

    # Size is the framework's concern: the tool returns the full text, and requests fit it per model.
    assert result["contents"] == [{"uri": "notion://docs/handbook", "mimeType": "text/plain", "text": HANDBOOK_DOC}]


@pytest.mark.asyncio
async def test_query_narrows_a_large_listing_to_matching_resources(monkeypatch) -> None:
    docs = _docs_server(extra_pages=150)
    network = _McpNetwork(monkeypatch)
    async with (
        _connected_servers(network, {"docs": docs.streamable_http_app()}) as tools,
        _running(docs.session_manager),
    ):
        [(server, tool_name)] = tools.items()
        set_tools({tool_name})
        by_title = _result(await _run(list_mcp_resources, {"server": server, "query": "DURABLE"}))
        by_uri = _result(await _run(list_mcp_resources, {"server": server, "query": "handbook"}))
        templates = _result(await _run(list_mcp_resources, {"server": server, "kind": "templates", "query": "README"}))

    assert by_title["page_item_count"] == 153
    assert [item["uri"] for item in by_title["items"]] == ["notion://docs/memory"]
    assert [item["uri"] for item in by_uri["items"]] == ["notion://docs/handbook"]
    assert [item["uriTemplate"] for item in templates["items"]] == ["repo://{owner}/{name}/readme"]


async def test_mcp_assignment_adds_resource_tools_and_removal_cleans_implicit_grants(monkeypatch, requires_database):
    from sqlalchemy import text

    from framework.agents.agent_factory import AgentFactory
    from framework.database.connection import get_database
    from framework.database.migration_models import Agent
    from framework.registry import TenantToolState
    from framework.tools.discovery import import_internal_tool_modules, import_tool_modules

    import_internal_tool_modules()
    import_tool_modules()
    db = await get_database()
    await TenantToolState().sync_system_tools_to_db(db)
    agent_id = f"mcp-resource-agent-{uuid.uuid4()}"
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
        await session.commit()
    docs = _docs_server()
    network = _McpNetwork(monkeypatch)
    try:
        await db.replace_agent_tool_assignments(agent_id, [])
        agent = await AgentFactory.create_from_db(agent_id)
        assert {"list_mcp_resources", "read_mcp_resource"}.isdisjoint(agent.list_tools())
        async with (
            _connected_servers(network, {"docs": docs.streamable_http_app()}) as tools,
            _running(docs.session_manager),
        ):
            [(server, name)] = tools.items()
            imported = (await ToolService.list_tools_by_names([name]))[0]
            await db.assign_tool_to_agent(agent_id, imported.id)
            agent = await AgentFactory.create_from_db(agent_id)
            names = agent.resolve_selected_tool_names(None)
            assert {name, "list_mcp_resources", "read_mcp_resource"} <= names
            assert {"list_mcp_resources", "read_mcp_resource"}.isdisjoint(
                agent.resolve_selected_tool_names(["read_attachment"])
            )
            set_tools(names)
            resources = _result(await _run(list_mcp_resources, {"server": server}, agent_id=agent_id))
            assert "notion://docs/memory" in [item["uri"] for item in resources["items"]]
            result = _result(
                await _run(read_mcp_resource, {"server": server, "uri": "notion://docs/memory"}, agent_id=agent_id)
            )
            assert result["contents"][0]["text"] == MEMORY_DOC
            await db.unassign_tool_from_agent(agent_id, imported.id)
            agent = await AgentFactory.create_from_db(agent_id)
            assert {"list_mcp_resources", "read_mcp_resource"}.isdisjoint(agent.list_tools())
            # A manually pinned reader and stale resolved catalog cannot retain a removed server grant.
            reader = (await ToolService.list_tools_by_names(["read_mcp_resource"]))[0]
            await db.assign_tool_to_agent(agent_id, reader.id)
            set_tools(names)
            request_count = len(network.requests)
            denied = await _run(read_mcp_resource, {"server": server, "uri": "notion://docs/memory"}, agent_id=agent_id)
            assert _error_type(denied) == "MCP_SERVER_NOT_CONNECTED"
            assert len(network.requests) == request_count
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()
