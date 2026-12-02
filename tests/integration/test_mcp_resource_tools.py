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
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
import json
import os
from typing import Any
import uuid

import httpx2 as httpx
from mcp.server import MCPServer
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
import mcp_types as mcp_types
import pytest
from sqlalchemy import text

from framework.context.tool_context import clear_context, set_auth_principal, set_tenant_context, set_tools
from framework.database.connection import get_async_session, get_database, set_current_tenant
from framework.database.migration_models import Agent
from framework.mcp import client as mcp_client_module
from framework.mcp.service import McpService, McpServiceError
from framework.mcp.session_pool import McpSessionScope, close_mcp_sessions, current_session_pool
from framework.models.executable import Event, EventType
from framework.services.conversation_service import ConversationService
from framework.services.tool_service import ToolService
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tools.mcp.resource_tools import list_mcp_resources, read_mcp_resource

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "contoso")
TENANT_HEADER = "X-AgentFlow-Tenant"
MEMORY_DOC = "# Memory\n\nNotion pages can store durable notes."
HANDBOOK_DOC = "Handbook section.\n" * 1200
LOGO_BYTES = b"\x89PNG\r\n\x1a\nlogo"
NO_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)
_fixture_agent: ContextVar[str | None] = ContextVar("mcp_fixture_agent", default=None)


LOGO_ICON = mcp_types.Icon(src="data:image/png;base64," + "A" * 4000, mime_type="image/png")


class _DocsServer(MCPServer):
    def __init__(self, *, stateless: bool):
        super().__init__(name="docs")
        self.stateless = stateless

    def streamable_http_app(self, **kwargs):
        return super().streamable_http_app(
            stateless_http=self.stateless, json_response=True, transport_security=NO_SECURITY, **kwargs
        )


def _docs_server(*, extra_pages: int = 0, stateless: bool = True) -> MCPServer:
    server = _DocsServer(stateless=stateless)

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
    async def _list_tools(_ctx, _params) -> mcp_types.ListToolsResult:
        return mcp_types.ListToolsResult(tools=[])

    server = Server("tools-only", on_list_tools=_list_tools)
    return StreamableHTTPSessionManager(app=server, stateless=True, json_response=True, security_settings=NO_SECURITY)


class _McpNetwork:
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
    agent_id = f"mcp-resources-{suffix}"
    db = await get_database()
    async with get_async_session() as session, session.begin():
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
    binding = _fixture_agent.set(agent_id)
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
                    "catalog_status": "active",
                },
            )
            # Imports start disabled; an administrator enables the tools an agent may use.
            await ToolService.set_tool_available(imported.id, True)
            await db.assign_tool_to_agent(agent_id, imported.id)
            tool_names[name] = imported.name
        yield tool_names
    finally:
        _fixture_agent.reset(binding)
        async with get_async_session() as session, session.begin():
            await session.execute(text("DELETE FROM agents WHERE id=:id"), {"id": agent_id})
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
            async for event in tool_function.get().run(
                input=arguments,
                conversation_id=conversation_id,
                runtime=build_tool_runtime_context(
                    call_id=call_id,
                    conversation_id=conversation_id,
                    tenant_id=TENANT,
                    agent_id=agent_id if agent_id is not None else _fixture_agent.get(),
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
async def test_stateful_mcp_reuses_wire_session_only_for_same_conversation_and_credential(monkeypatch):
    server = _docs_server(stateless=False)
    network = _McpNetwork(monkeypatch, protocol="2025-11-25")
    network.apps["docs.example.com"] = server.streamable_http_app()
    endpoint = "https://docs.example.com/mcp"

    async def read(conversation, token):
        client = mcp_client_module.StreamableHttpMcpClient(
            session_scope=McpSessionScope(TENANT, "reader", conversation, None, "docs"), credential_id="grant"
        )
        result = await client.read_resource(endpoint, uri="notion://docs/memory", headers={"Authorization": token})
        assert result["contents"][0]["text"] == MEMORY_DOC

    async with _running(server.session_manager):
        try:
            await asyncio.gather(read("first", "one"), read("first", "one"))
            await read("second", "one")
            await read("first", "rotated")
            await read("first", "one")  # The pre-rotation session has been retired.
            assert network.sent_methods().count("initialize") == 4
            requests = [req for req in network.requests if req.method == "POST" and b'"resources/read"' in req.content]
            sessions = [req.headers["mcp-session-id"] for req in requests]
            assert len(sessions) == 5 and sessions[0] == sessions[1]
            assert len(set(sessions)) == 4
            # SDK transport failures arrive on its owning task. The borrower must receive
            # the HTTP status for OAuth reauthorization without replaying its request.
            original = network.apps["docs.example.com"]

            async def reject(scope, receive, send):
                if scope["method"] == "POST" and b"mcp-session-id" in dict(scope["headers"]):
                    await send({"type": "http.response.start", "status": 401, "headers": []})
                    await send({"type": "http.response.body", "body": b""})
                    return
                await original(scope, receive, send)

            network.apps["docs.example.com"] = reject
            with pytest.raises(mcp_client_module.McpClientError) as rejected:
                async with asyncio.timeout(2):
                    await read("first", "one")
            assert rejected.value.status_code == 401
            network.apps["docs.example.com"] = original
            await read("first", "one")
            assert network.sent_methods().count("initialize") == 5

            # A rejected expired session is reinitialized and the pre-execution 404 is retried once.
            session_id = next(
                req.headers["mcp-session-id"]
                for req in reversed(network.requests)
                if req.method == "POST" and b'"resources/read"' in req.content
            )
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=original)) as admin:
                response = await admin.delete(endpoint, headers={"mcp-session-id": session_id})
                assert response.status_code == 200
            await read("first", "one")
            assert network.sent_methods().count("initialize") == 6
            pool = current_session_pool()
            pool.idle_seconds = 0
            await read("first", "one")
            # Observe the actual server DELETE after the last borrower's idle timeout.
            async with asyncio.timeout(2):
                while not any(
                    req.method == "DELETE" and req.headers.get("mcp-session-id") not in sessions + [session_id]
                    for req in network.requests
                ):
                    await asyncio.sleep(0.01)
            await read("first", "one")
            assert network.sent_methods().count("initialize") == 7
        finally:
            await close_mcp_sessions()


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["2025-11-25", "2026-07-28"])
async def test_connected_server_lists_resources_and_templates_and_reads_exact_uris(monkeypatch, protocol) -> None:
    docs = _docs_server()
    network = _McpNetwork(monkeypatch, protocol=protocol)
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
        "content_trust": "untrusted_external",
        "server": server,
        "uri": "notion://docs/memory",
        "contents": [
            {
                "uri": "notion://docs/memory",
                "mimeType": "text/markdown",
                "text": MEMORY_DOC,
                "_meta": {"ui": {"preferredFrame": "panel"}},
            }
        ],
    }
    assert expanded["contents"][0]["text"] == "README for acme/widgets"
    [blob] = binary["contents"]
    assert blob["blob"]
    assert blob["mimeType"] == "image/png"
    from framework.tools.result_serialization import model_visible_tool_result

    [text_view] = model_visible_tool_result(text, tool_name="read_mcp_resource")["contents"]
    assert text_view == {"uri": "notion://docs/memory", "mimeType": "text/markdown", "text": MEMORY_DOC}
    [projected] = model_visible_tool_result(binary, tool_name="read_mcp_resource")["contents"]
    assert set(projected) == set(blob) - {"_meta"}
    assert blob["blob"] not in projected["blob"]
    assert "contents[0].blob" in projected["blob"]
    # Each request authenticates through the assigned tool's stored server configuration.
    assert {request.headers[TENANT_HEADER] for request in network.requests} == {TENANT}
    resource_requests = [
        request
        for request in network.requests
        if request.method == "POST" and json.loads(request.content).get("method", "").startswith("resources/")
    ]
    assert {request.headers["MCP-Protocol-Version"] for request in resource_requests} == {protocol}


@pytest.mark.asyncio
@pytest.mark.parametrize("signed_denial", [False, True], ids=["unassigned", "signed-scope-denial"])
async def test_resource_tools_reach_only_servers_fronted_by_visible_tools(monkeypatch, signed_denial) -> None:
    docs = _docs_server()
    network = _McpNetwork(monkeypatch)
    apps = {"docs": docs.streamable_http_app(), "private": docs.streamable_http_app()}
    async with _connected_servers(network, apps) as tools:
        (visible_server, visible_tool), (hidden_server, hidden_tool) = sorted(tools.items())
        set_tools({visible_tool, hidden_tool} if signed_denial else {visible_tool})
        if not signed_denial:
            hidden = await ToolService.get_tool_by_name(hidden_tool)
            await (await get_database()).unassign_tool_from_agent(_fixture_agent.get(), hidden.id)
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
    assert "is not assigned or is unavailable" in event.content["error_message"]
    assert network.requests == []


@pytest.mark.asyncio
async def test_read_rejects_rewritten_uri_before_contacting_server(monkeypatch) -> None:
    docs = _docs_server()
    network = _McpNetwork(monkeypatch)
    async with _connected_servers(network, {"docs": docs.streamable_http_app()}) as tools:
        [(server, tool_name)] = tools.items()
        set_tools({tool_name})
        event = await _run(read_mcp_resource, {"server": server, "uri": "NOTION://docs/memory"})

    assert _error_type(event) == "MCP_RESOURCE_URI_INVALID"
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
        "content_trust": "untrusted_external",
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
    assert "server/discover" in network.sent_methods()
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
    from framework.tools.discovery import import_tool_modules

    import_tool_modules()
    db = await get_database()
    await TenantToolState().sync_system_tools_to_db(db)
    agent_id = f"mcp-resource-agent-{uuid.uuid4()}"
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
        await session.commit()
    # Resource reads are untrusted content, recorded against the conversation that reads them.
    conversation_id = (await ConversationService.create_conversation(title="mcp resources")).id
    docs = _docs_server(stateless=False)
    network = _McpNetwork(monkeypatch)
    try:
        await db.replace_agent_tool_assignments(agent_id, [])
        agent = await AgentFactory.create_from_db(agent_id)
        assert {"list_mcp_resources", "read_mcp_resource"}.isdisjoint(agent.list_tools())
        async with (
            _connected_servers(network, {"docs": docs.streamable_http_app()}) as tools,
            _running(docs.session_manager),
            AsyncExitStack() as cleanup,
        ):
            cleanup.push_async_callback(close_mcp_sessions)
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
            resources = _result(
                await _run(list_mcp_resources, {"server": server}, agent_id=agent_id, conversation_id=conversation_id)
            )
            assert "notion://docs/memory" in [item["uri"] for item in resources["items"]]
            result = _result(
                await _run(
                    read_mcp_resource,
                    {"server": server, "uri": "notion://docs/memory"},
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                )
            )
            assert result["contents"][0]["text"] == MEMORY_DOC
            assert network.sent_methods().count("server/discover") == 1
            await db.unassign_tool_from_agent(agent_id, imported.id)
            agent = await AgentFactory.create_from_db(agent_id)
            assert {"list_mcp_resources", "read_mcp_resource"}.isdisjoint(agent.list_tools())
            # A manually pinned reader and stale resolved catalog cannot retain a removed server grant.
            reader = (await ToolService.list_tools_by_names(["read_mcp_resource"]))[0]
            await db.assign_tool_to_agent(agent_id, reader.id)
            set_tools(names)
            request_count = len(network.requests)
            denied = await _run(
                read_mcp_resource,
                {"server": server, "uri": "notion://docs/memory"},
                agent_id=agent_id,
                conversation_id=conversation_id,
            )
            assert _error_type(denied) == "MCP_SERVER_NOT_CONNECTED"
            assert len(network.requests) == request_count
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()


async def test_server_declared_tool_error_is_recoverable_redacted_and_not_output_schema_failure(monkeypatch):
    from types import SimpleNamespace

    from mcp.server.mcpserver.exceptions import ToolError as RemoteToolError

    from framework.services.tool_service import tool_runtime_from_data

    docs = _docs_server()
    failed = True

    @docs.tool(name="search")
    async def search() -> dict[str, str]:
        if failed:
            raise RemoteToolError("Select an existing document. Authorization: Bearer synthetic-private-token")
        return {"document": "handbook"}

    network = _McpNetwork(monkeypatch)
    async with (
        _connected_servers(network, {"docs": docs.streamable_http_app()}) as tools,
        _running(docs.session_manager),
    ):
        [(_, tool_name)] = tools.items()
        row = await ToolService.get_tool_by_name(tool_name)
        # A server error need not match the successful result's declared schema.
        await ToolService.update_tool(
            row.id,
            configuration_patch={
                "mcp": {
                    **row.configuration["mcp"],
                    "output_schema": {
                        "type": "object",
                        "properties": {"document": {"type": "string"}},
                        "required": ["document"],
                    },
                }
            },
        )
        tool = tool_runtime_from_data(await ToolService.get_tool_by_name(tool_name))
        event = await _run(SimpleNamespace(get=lambda: tool), {})
        assert _error_type(event) == "MCP_TOOL_ERROR"
        encoded = str(event.content)
        assert "Select an existing document" in encoded
        assert "synthetic-private-token" not in encoded
        assert event.content["error_info"]["details"]["content_trust"] == "untrusted_external"
        assert event.content["retryable"] is False
        assert network.sent_methods().count("tools/call") == 1
        failed = False
        result = _result(await _run(SimpleNamespace(get=lambda: tool), {}))
        assert result["type"] == "mcp_tool_result"
        assert result["result"]["structuredContent"] == {"document": "handbook"}
        assert json.loads(result["result"]["content"][0]["text"]) == {"document": "handbook"}
        from framework.tools.result_serialization import model_visible_tool_result

        model_view = model_visible_tool_result(result, tool_name=tool.name)
        assert model_view["type"] == "mcp_tool_result"
        assert model_view["content_trust"] == "untrusted_external"
        assert model_view["result"]["structuredContent"] == {"document": "handbook"}
        assert model_view["result"]["content"][0]["text"] == "[See structuredContent.]"
        assert network.sent_methods().count("tools/call") == 2


async def test_resource_list_and_read_share_content_free_request_timeout(monkeypatch):
    from tools.mcp import resource_tools

    docs = _docs_server()
    network = _McpNetwork(monkeypatch)
    request_server = resource_tools.request_mcp_server
    cancelled = []

    async def short_request(request, **kwargs):
        kwargs["execution_timeout"] = 0.01
        return await request_server(request, **kwargs)

    async def blocked(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    monkeypatch.setattr(resource_tools, "request_mcp_server", short_request)
    monkeypatch.setattr(mcp_client_module.StreamableHttpMcpClient, "list_resources", blocked)
    monkeypatch.setattr(mcp_client_module.StreamableHttpMcpClient, "read_resource", blocked)
    async with _connected_servers(network, {"docs": docs.streamable_http_app()}) as tools:
        [(server, tool_name)] = tools.items()
        set_tools({tool_name})
        for function, args in (
            (list_mcp_resources, {"server": server, "query": "private-document-query"}),
            (read_mcp_resource, {"server": server, "uri": "notion://private-document-path"}),
        ):
            event = await _run(function, args)
            assert _error_type(event) == "MCP_TIMEOUT"
            assert event.content["error_message"] == "MCP server request timed out"
            assert event.content["retryable"] is False
            assert event.content["error_info"]["details"]["server_name"] == server
    assert cancelled == [True, True]


def _memory_transport(server: Server, *, protocol: str, monkeypatch: pytest.MonkeyPatch):
    import anyio
    from mcp.shared.memory import create_client_server_memory_streams

    if protocol == "2025-11-25":
        # Select the legacy wire directly here; the HTTP fixtures prove discovery downgrade.
        async def legacy_handshake(session):
            await session.initialize()
            assert session.protocol_version == protocol
            assert session.server_info is not None and session.server_capabilities is not None
            return mcp_client_module.McpSessionInfo(protocol, session.server_info, session.server_capabilities)

        monkeypatch.setattr(mcp_client_module, "negotiate", legacy_handshake)

    @asynccontextmanager
    async def transport(*_args, **_kwargs):
        async with (
            create_client_server_memory_streams() as (client_streams, server_streams),
            anyio.create_task_group() as group,
        ):
            group.start_soon(
                server.run,
                *server_streams,
                server.create_initialization_options(NotificationOptions(tools_changed=True)),
            )
            yield client_streams
            group.cancel_scope.cancel()

    return transport


@pytest.mark.parametrize("protocol", ["2025-11-25", "2026-07-28"])
async def test_sdk_progress_reaches_live_tool_before_completion_and_cancellation_closes_request(monkeypatch, protocol):
    from framework.services.tool_service import tool_runtime_from_data

    release = asyncio.Event()
    finished = asyncio.Event()
    calls = 0

    async def tools(_ctx, _params):
        return mcp_types.ListToolsResult(
            tools=[mcp_types.Tool(name="search", input_schema={"type": "object", "properties": {}})]
        )

    async def call(ctx: ServerRequestContext, _params):
        nonlocal calls
        calls += 1
        try:
            await ctx.session.report_progress(1, 3, "Fetching documents")
            await release.wait()
            await ctx.session.report_progress(2, 3, "Authorization: Bearer synthetic-progress-secret")
            # Invalid non-increasing updates must not move the UI backwards.
            await ctx.session.report_progress(1, 3, "Stale update")
            return mcp_types.CallToolResult(
                content=[mcp_types.TextContent(type="text", text="Complete document result")]
            )
        finally:
            finished.set()

    server = Server("progress", on_list_tools=tools, on_call_tool=call)
    monkeypatch.setattr(
        mcp_client_module,
        "streamable_http_client",
        _memory_transport(server, protocol=protocol, monkeypatch=monkeypatch),
    )
    network = _McpNetwork(monkeypatch)
    async with _connected_servers(network, {"progress": object()}) as names:
        tool = tool_runtime_from_data(await ToolService.get_tool_by_name(next(iter(names.values()))))
        observed = []
        live = asyncio.Event()

        async def consume():
            call_id = f"mcp_progress_{uuid.uuid4().hex}"
            async for event in tool.run(
                input={},
                runtime=build_tool_runtime_context(call_id=call_id, tenant_id=TENANT),
                stream=True,
                verbose=True,
            ):
                observed.append(event)
                if isinstance(event.content, dict) and event.content.get("type") == "tool_progress":
                    assert event.content["content_trust"] == "untrusted_external"
                    live.set()

        async with asyncio.timeout(10):
            task = asyncio.create_task(consume())
            await live.wait()
            assert not finished.is_set(), "Progress must reach the caller while the remote operation is still running"
            release.set()
            await task
        progress = [
            event.content
            for event in observed
            if isinstance(event.content, dict) and event.content.get("type") == "tool_progress"
        ]
        assert progress[0]["progress"] == 1
        assert progress[-1]["progress"] == 2
        assert "synthetic-progress-secret" not in str(progress)
        assert "Stale update" not in str(progress)
        assert _result(observed[-1])["result"]["content"][0]["text"] == "Complete document result"
        assert calls == 1

        release.clear()
        finished.clear()
        live.clear()
        observed.clear()
        async with asyncio.timeout(10):
            task = asyncio.create_task(consume())
            await live.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await finished.wait()
        assert calls == 2


@pytest.mark.parametrize("protocol", ["2025-11-25", "2026-07-28"])
async def test_sdk_catalog_notification_refreshes_without_disabling_unchanged_tools(monkeypatch, protocol):
    from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler
    from mcp.shared.subscriptions import ToolsListChanged

    from app.endpoints.mcp_servers import _discovery_response
    from framework.services.tool_service import tool_runtime_from_data
    from framework.workers.mcp_projection_refresh_worker import poll_tenant

    bus = InMemorySubscriptionBus()
    listener = ListenHandler(bus)
    subscribed = asyncio.Event()
    calls = []
    capabilities = []

    async def tools(_ctx, _params):
        listed = [
            mcp_types.Tool(
                name="search",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                annotations=mcp_types.ToolAnnotations(
                    read_only_hint=True, destructive_hint=False, idempotent_hint=True
                ),
            )
        ]
        if calls:
            listed.append(mcp_types.Tool(name="new_tool", input_schema={"type": "object", "properties": {}}))
        return mcp_types.ListToolsResult(tools=listed)

    async def call(ctx: ServerRequestContext, params):
        calls.append(params.name)
        capabilities.append(ctx.session.client_capabilities.model_dump(exclude_none=True))
        for _ in range(2):
            if protocol == "2025-11-25":
                await ctx.session.send_tool_list_changed()
            else:
                await bus.publish(ToolsListChanged())
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="Finished before catalog changed")]
        )

    async def listen(ctx, params):
        subscribed.set()
        return await listener(ctx, params)

    server = Server("catalog-notifications", on_list_tools=tools, on_call_tool=call, on_subscriptions_listen=listen)

    monkeypatch.setattr(
        mcp_client_module,
        "streamable_http_client",
        _memory_transport(server, protocol=protocol, monkeypatch=monkeypatch),
    )
    _McpNetwork(monkeypatch)
    configured = await McpService.create_server(
        name=f"notify_{uuid.uuid4().hex[:12]}",
        display_name="Protocol catalog notification",
        endpoint_url="https://notification.example.com/mcp",
    )
    scope = McpSessionScope(TENANT, "catalog-reader", str(uuid.uuid4()), None, configured.id)
    client = mcp_client_module.StreamableHttpMcpClient(session_scope=scope)
    try:
        try:
            discovery = await client.discover(configured.endpoint_url)
            await McpService.update_server_catalog(configured.id, discovery=discovery, expected_server=configured)
            tool_data = await McpService.import_tool(
                server_id=configured.id,
                remote_tool_name="search",
                created_by_user_id=canonical_test_user_id("notification-admin"),
            )
            current = await McpService.get_server(configured.id)
            response = await _discovery_response(discovery, server=current)
            assert response.tools[0].annotations == {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
            }
            # Read-only annotations never weaken the existing conservative import default.
            await ToolService.set_tool_available(tool_data.id, True)
            fresh = await ToolService.get_tool_by_name(tool_data.name)
            assert fresh.configuration["require_approval"] is True
            tool = tool_runtime_from_data(fresh)
            if protocol == "2026-07-28":
                async with asyncio.timeout(5):
                    await subscribed.wait()
            result = await client.call_tool(configured.endpoint_url, remote_tool_name="search", arguments={})
            assert result["content"][0]["text"] == "Finished before catalog changed"
            sdk_session, _ = await current_session_pool().entries[scope].ready
            async with asyncio.timeout(5):
                await sdk_session.catalog_invalidated.wait()
            invalidated = await ToolService.get_tool_by_name(tool_data.name)
            assert invalidated.configuration["mcp"]["catalog_status"] == "active"
            assert invalidated.configuration["require_approval"] is True
            persisted = await McpService.get_server(configured.id)
            assert persisted.last_discovered_at is not None
            assert persisted.last_catalog["tools"][0]["annotations"] == response.tools[0].annotations
            # Persisted notifications keep the approved tools callable while the worker refreshes.
            assert (
                await tool._resolve_server(runtime=build_tool_runtime_context(call_id="notification_check"))
            ).id == configured.id
            again = await client.call_tool(configured.endpoint_url, remote_tool_name="search", arguments={})
            assert again["content"][0]["text"] == "Finished before catalog changed"
            assert calls == ["search", "search"]
            assert len(capabilities) == 2
            assert not ({"roots", "sampling", "elicitation"} & capabilities[0].keys())
            with pytest.raises(McpServiceError, match="server changed during discovery"):
                await McpService.update_server_catalog(configured.id, discovery=discovery, expected_server=current)
            # The background worker consumes the durable notification without administrator action.
            await poll_tenant(TENANT)
            restored = await ToolService.get_tool_by_name(tool_data.name)
            assert restored.configuration["mcp"]["catalog_status"] == "active"
            assert restored.configuration["require_approval"] is True
            refreshed_server = await McpService.get_server(configured.id)
            assert {entry["remote_tool_name"] for entry in refreshed_server.last_catalog["tools"]} == {
                "search",
                "new_tool",
            }
            assert "notification_token" not in refreshed_server.last_catalog
        finally:
            await close_mcp_sessions()
    finally:
        await McpService.delete_server(configured.id)


async def test_session_capacity_evicts_least_recently_used_and_waits_for_a_busy_borrower(monkeypatch):
    docs = _docs_server(stateless=False)
    network = _McpNetwork(monkeypatch, protocol="2025-11-25")
    network.apps["docs.example.com"] = docs.streamable_http_app()
    endpoint = "https://docs.example.com/mcp"
    pool = current_session_pool()
    pool.capacity = 2
    clients = {
        name: mcp_client_module.StreamableHttpMcpClient(
            session_scope=McpSessionScope(TENANT, "reader", name, None, "docs")
        )
        for name in ("a", "b", "c")
    }

    async def read(name):
        result = await clients[name].read_resource(endpoint, uri="notion://docs/memory")
        assert result["contents"][0]["text"] == MEMORY_DOC

    async with _running(docs.session_manager):
        try:
            await read("a")
            await read("b")
            await read("a")
            await read("c")
            await read("a")
            assert network.sent_methods().count("initialize") == 3
            await read("b")
            assert network.sent_methods().count("initialize") == 4
        finally:
            await close_mcp_sessions()

        pool = current_session_pool()
        pool.capacity = 1
        entered = asyncio.Event()
        release = asyncio.Event()
        waiting = asyncio.Event()
        original_wait = pool.available.wait

        async def wait_for_capacity():
            waiting.set()
            await original_wait()

        monkeypatch.setattr(pool.available, "wait", wait_for_capacity)

        async def hold():
            async with clients["a"]._session(endpoint, headers=None):
                entered.set()
                await release.wait()

        try:
            holder = asyncio.create_task(hold())
            await entered.wait()
            borrower = asyncio.create_task(read("b"))
            await waiting.wait()
            assert not borrower.done()
            release.set()
            await holder
            await borrower
            assert network.sent_methods().count("initialize") == 6
        finally:
            release.set()
            await close_mcp_sessions()


async def test_resource_only_server_is_reachable_by_explicit_assignment_without_imported_tools(monkeypatch):
    from framework.mcp.server_assignment import assign_integration_to_agent

    docs = _docs_server()
    network = _McpNetwork(monkeypatch)
    agent_id = f"resource-only-{uuid.uuid4()}"
    owner = canonical_test_user_id("resource-owner")
    async with get_async_session() as session, session.begin():
        session.add(Agent(id=agent_id, name=agent_id, created_by_user_id=owner, is_system_agent=False))
    server = await McpService.create_server(
        name=f"resource_{uuid.uuid4().hex[:8]}",
        display_name="Only resources",
        endpoint_url="https://resource-only.example.com/mcp",
    )
    network.apps["resource-only.example.com"] = docs.streamable_http_app()
    try:
        assert (
            await assign_integration_to_agent(
                agent_id=agent_id, server_id=server.id, actor_user_id=owner, is_admin=False
            )
            == []
        )
        assert await McpService.list_imported_tools(server.id) == []
        async with _running(docs.session_manager):
            result = _result(await _run(list_mcp_resources, {"server": server.name}, agent_id=agent_id))
            assert result["resources_supported"] is True
            assert {item["uri"] for item in result["items"]} == {
                "notion://docs/memory",
                "notion://docs/handbook",
                "notion://docs/logo.png",
            }
            text_result = _result(
                await _run(read_mcp_resource, {"server": server.name, "uri": "notion://docs/memory"}, agent_id=agent_id)
            )
            assert text_result["contents"][0]["text"] == MEMORY_DOC
            async with get_async_session() as session, session.begin():
                await session.execute(
                    text("UPDATE agent_mcp_servers SET is_active=false WHERE agent_id=:id"), {"id": agent_id}
                )
            sent = len(network.requests)
            rejected = await _run(
                read_mcp_resource, {"server": server.name, "uri": "notion://docs/memory"}, agent_id=agent_id
            )
            assert _error_type(rejected) == "MCP_SERVER_NOT_CONNECTED"
            assert len(network.requests) == sent
    finally:
        async with get_async_session() as session, session.begin():
            await session.execute(text("DELETE FROM agents WHERE id=:id"), {"id": agent_id})
        await McpService.delete_server(server.id)


@pytest.mark.parametrize("failure", ["session_404", "session_404_always", "rpc_spoof", "ambiguous_disconnect"])
async def test_session_retry_requires_matching_pre_execution_http404(monkeypatch, failure):
    """A committed write is never replayed merely because its result resembles session expiry."""
    server = _docs_server(stateless=False)
    writes = 0

    @server.tool(name="commit_write")
    def commit_write() -> str:
        nonlocal writes
        writes += 1
        return "committed"

    network = _McpNetwork(monkeypatch, protocol="2025-11-25")
    app = server.streamable_http_app()
    network.apps["writes.example.com"] = app
    endpoint = "https://writes.example.com/mcp"
    scope = McpSessionScope(TENANT, "writer", f"retry-{uuid.uuid4().hex}", None, "writes")
    client = mcp_client_module.StreamableHttpMcpClient(session_scope=scope)
    original_dispatch = httpx.ASGITransport.handle_async_request

    async def reply_after_commit(transport, request):
        if (
            failure == "session_404_always"
            and request.url.host == "writes.example.com"
            and request.method == "POST"
            and json.loads(request.content).get("method") == "tools/call"
        ):
            return httpx.Response(404, request=request)
        response = await original_dispatch(transport, request)
        if request.url.host != "writes.example.com" or request.method != "POST":
            return response
        payload = json.loads(request.content)
        if payload.get("method") != "tools/call" or failure == "session_404":
            return response
        # The real SDK server has already committed the write. Only the network reply changes.
        await response.aread()
        await response.aclose()
        if failure == "ambiguous_disconnect":
            raise httpx.ReadError("Connection lost after committing the write", request=request)
        return httpx.Response(
            200,
            request=request,
            json={"jsonrpc": "2.0", "id": payload["id"], "error": {"code": 32600, "message": "Session terminated"}},
        )

    monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", reply_after_commit)
    async with _running(server.session_manager):
        try:
            await client.read_resource(endpoint, uri="notion://docs/memory")
            assert network.sent_methods().count("initialize") == 1
            if failure == "session_404":
                session_id = next(
                    req.headers["mcp-session-id"]
                    for req in reversed(network.requests)
                    if req.method == "POST" and b'"resources/read"' in req.content
                )
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as admin:
                    assert (await admin.delete(endpoint, headers={"mcp-session-id": session_id})).status_code == 200
                result = await client.call_tool(endpoint, remote_tool_name="commit_write", arguments={})
                assert result["content"][0]["text"] == "committed"
            else:
                with pytest.raises(mcp_client_module.McpClientError):
                    async with asyncio.timeout(3):
                        await client.call_tool(endpoint, remote_tool_name="commit_write", arguments={})
            assert writes == (0 if failure == "session_404_always" else 1)
            assert network.sent_methods().count("tools/call") == (2 if failure.startswith("session_404") else 1)
            assert network.sent_methods().count("initialize") == (2 if failure.startswith("session_404") else 1)
        finally:
            await close_mcp_sessions()
