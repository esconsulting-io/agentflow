"""Real custom/MCP execution must preserve data beyond client and model previews."""

import base64
from collections import deque
from contextlib import asynccontextmanager
import io
import json
from unittest.mock import AsyncMock
from uuid import uuid4

from aiohttp import web
import httpx2
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, EmbeddedResource, ImageContent, TextContent, TextResourceContents
from PIL import Image
import pytest
from sqlalchemy import text

from agentflow_core.agents.conversation_memory import ConversationMemoryManager
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.artifacts.result_preview import MAX_TOOL_EVENT_CONTENT_CHARS
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.history_rebuilder import build_sub_agent_scoped_history, rebuild
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.file_views import append_view_images
from agentflow_core.first_party.builtins.cached_result import get_cached_result
from agentflow_core.integrations.custom_api_catalog import CustomApiRuntimeDefinition, get_custom_api_catalog
from agentflow_core.integrations.custom_api_models import build_custom_api_operation_configuration
from agentflow_core.integrations.failure_ledger import record_integration_failure
from agentflow_core.mcp import client as mcp_client
from agentflow_core.mcp.service import McpService
from agentflow_core.model_requests.message_metadata import TOOL_IMAGE_BLOCKS_KEY
from agentflow_core.models.executable import EventType, ExecutionContext
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tool_results.response_content import format_tool_response_content
from agentflow_core.tool_results.result_bounding import (
    count_tool_message_tokens,
    dumps_tool_message,
    fit_tool_messages_to_model,
    tool_result_budget_tokens,
)
from agentflow_core.tools import custom_api_runtime
from agentflow_core.tools.result_serialization import tool_result_to_json_string
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.sandbox.sugarbun_pool import shutdown_sugarbun_worker_pool
from agentflow_core.tools.tool_manager import ToolManager
from agentflow_core.tools.tool_service import ToolService, tool_runtime_from_data
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.mcp_wire import route_mcp_client_to
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]
MODEL = "anthropic/claude-sonnet-4-5"
UI_META_MARKER = "UI_ONLY_CACHE_METADATA"
BUSINESS_META_MARKER = "BUSINESS_META_MUST_REMAIN"
LONG_BUSINESS_KEY = "domain_" + "long_field_" * 30
ORDINAL_VALUE = "ORDINAL_SELECTOR_MUST_RETURN_THIS_STRING"


_image = io.BytesIO()
Image.new("RGB", (2, 2), color="red").save(_image, format="PNG")
MCP_IMAGE_DATA = base64.b64encode(_image.getvalue()).decode()


@asynccontextmanager
async def _source_tool(kind, payload, monkeypatch, runtime, requests=None):
    name = f"large_{uuid4().hex[:12]}"
    if kind in {"javascript", "javascript_text", "javascript_array"}:
        document_chars = len(payload["document"]) - len("END_OF_DOCUMENT")
        result_source = f"{{document: 'x'.repeat({document_chars}) + 'END_OF_DOCUMENT', status: 'ok'}}"
        path = "document"
        expected = payload
        if kind == "javascript_text":
            result_source = f"'x'.repeat({document_chars}) + 'END_OF_DOCUMENT'"
            path = None
            expected = {"result": payload["document"], "type": "string"}
        elif kind == "javascript_array":
            result_source = f"[{result_source}]"
            path = "[0].document"
            expected = {"result": [payload], "type": "other"}
        tool = tool_runtime_from_data(
            ToolData(
                is_public=True,
                id=str(uuid4()),
                name=name,
                description="Return a large document",
                source="custom",
                function_code=f"export function {name}() {{ return {result_source}; }}",
                configuration={
                    "sandbox_mode": "sugarbun",
                    "export_name": name,
                    "param_names": [],
                    "secure_execution": True,
                    "args_schema": {"type": "object", "properties": {}},
                    "auth": "service",
                },
            )
        )
        try:
            yield tool, path, expected, {}
        finally:
            await shutdown_sugarbun_worker_pool()
        return
    if kind == "custom_api":

        async def respond(_request):
            return web.json_response(payload)

        app = web.Application()
        app.router.add_get("/document", respond)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = runner.addresses[0][1]
            integration_id = str(uuid4())
            definition = CustomApiRuntimeDefinition(
                id=integration_id,
                display_name="Example API",
                base_url=f"http://127.0.0.1:{port}",
                auth_type="none",
                auth_header_name=None,
                is_active=True,
            )
            monkeypatch.setattr(get_custom_api_catalog(), "get_runtime_definition", AsyncMock(return_value=definition))
            monkeypatch.setattr(custom_api_runtime, "assert_url_fetch_allowed", AsyncMock())
            config = build_custom_api_operation_configuration(
                integration_id=integration_id,
                operation_key="document",
                method="GET",
                path="/document",
                parameters=[],
                request_body_schema=None,
                request_body_required=False,
            )[0]
            tool = tool_runtime_from_data(
                ToolData(
                    is_public=True,
                    id=str(uuid4()),
                    name=name,
                    description="Read document",
                    function_code=None,
                    source="custom",
                    configuration={
                        "custom_api": config,
                        "auth": "service",
                        "supports_async": False,
                        "execution_timeout": 30.0,
                        "require_approval": False,
                    },
                )
            )
            yield tool, "data.document", {"status_code": 200, "data": payload}, {}
        finally:
            await runner.cleanup()
        return
    if kind == "mcp_resource":
        from mcp.server.lowlevel import Server
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
        from mcp_types import BlobResourceContents, ListResourcesResult, ReadResourceResult

        from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
        from agentflow_core.bundled.tools.mcp.resource_tools import read_mcp_resource
        from agentflow_core.mcp.server_assignment import assign_integration_to_agent
        from agentflow_core.tools.discovery import import_tool_modules

        uri = "resource://fixture/document"
        contents = [
            {"uri": uri, "mimeType": "text/plain", "text": payload["document"], "_meta": {"ui": UI_META_MARKER}},
            {"uri": uri + "#image", "mimeType": "image/png", "blob": MCP_IMAGE_DATA, "_meta": {"ui": UI_META_MARKER}},
        ]

        async def read(ctx, params):
            return ReadResourceResult(
                contents=[
                    TextResourceContents.model_validate(contents[0]),
                    BlobResourceContents.model_validate(contents[1]),
                ]
            )

        async def listing(ctx, params):
            return ListResourcesResult(resources=[])

        server = Server("resource-lifecycle", on_read_resource=read, on_list_resources=listing)
        manager = StreamableHTTPSessionManager(
            server,
            stateless=True,
            json_response=True,
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )

        async def app(scope, receive, send):
            if requests is not None:
                requests.append(scope["method"])
            await manager.handle_request(scope, receive, send)

        monkeypatch.setattr(mcp_client, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
        route_mcp_client_to(monkeypatch, httpx2.ASGITransport(app=app))
        record = await McpService.create_server(
            name=name, display_name=name, endpoint_url="https://resource-lifecycle.example/mcp"
        )
        try:
            import_tool_modules()
            await create_tenant_tool_state().sync_system_tools_to_db(await get_database())
            await assign_integration_to_agent(
                agent_id=runtime.identity.agent_id,
                server_id=record.id,
                actor_user_id=runtime.identity.user_id,
                is_admin=True,
            )
            async with manager.run():
                yield (
                    read_mcp_resource.get(),
                    "contents[0].text",
                    {"server": name, "uri": uri, "contents": contents, "content_trust": "untrusted_external"},
                    {"server": name, "uri": uri},
                )
        finally:
            await McpService.delete_server(record.id)
        return
    server = MCPServer(
        "large-results",
    )

    @server.tool(name="document")
    def document() -> CallToolResult:
        """Fixture document with binary content that must survive model projection."""
        return CallToolResult(
            content=[
                TextContent(type="text", text=json.dumps(payload), **{"_meta": {"ui": UI_META_MARKER}}),
                ImageContent(
                    type="image", mimeType="image/png", data=MCP_IMAGE_DATA, **{"_meta": {"ui": UI_META_MARKER}}
                ),
                EmbeddedResource(
                    type="resource",
                    resource=TextResourceContents(
                        uri="resource://embedded/document",
                        text="public embedded text",
                        **{"_meta": {"ui": UI_META_MARKER}},
                    ),
                    **{"_meta": {"ui": UI_META_MARKER}},
                ),
            ],
            structuredContent=payload,
            **{"_meta": {"ui": UI_META_MARKER}},
        )

    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    monkeypatch.setattr(mcp_client, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    route_mcp_client_to(monkeypatch, httpx2.ASGITransport(app=app))
    record = await McpService.create_server(
        name=name, display_name=name, endpoint_url="https://large-results.example.com/mcp"
    )
    try:
        imported = await ToolService.create_mcp_tool(
            user_id=canonical_test_user_id("svc|large-results"),
            name=f"mcp_{name}_document",
            description="Read document",
            require_approval=False,
            mcp_config={
                "server_id": record.id,
                "remote_tool_name": "document",
                "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                "output_schema": {
                    "type": "object",
                    "properties": {
                        "document": {"type": "string"},
                        "status": {"type": "string"},
                        LONG_BUSINESS_KEY: {"type": "string"},
                        "_meta": {
                            "type": "object",
                            "properties": {"business": {"type": "string"}},
                            "additionalProperties": False,
                        },
                    },
                    "required": ["document", "status", "_meta", LONG_BUSINESS_KEY],
                    "additionalProperties": False,
                },
                "tool_digest": "a" * 64,
                "catalog_status": "active",
            },
        )
        await ToolService.set_tool_available(imported.id, True)
        async with app.router.lifespan_context(app):
            yield tool_runtime_from_data(imported), "result.structuredContent.document", None, {}
    finally:
        await McpService.delete_server(record.id)


@pytest.mark.parametrize(
    "kind", ["javascript", "javascript_text", "javascript_array", "custom_api", "mcp", "mcp_resource"]
)
@pytest.mark.parametrize("document_chars", [100, 600_000], ids=["small", "above-client-and-history-caps"])
async def test_real_tool_execution_replays_and_pages_the_complete_result(
    kind, document_chars, monkeypatch, owned_agent_runtime
):
    """Detect truncation before persistence, source-specific fitting bypasses, and broken retrieval paths."""
    tenant = owned_agent_runtime.identity.tenant_id
    user_id = owned_agent_runtime.identity.user_id
    agent_id = owned_agent_runtime.identity.agent_id
    conversation = await ConversationService.create_conversation(
        title="Large result lifecycle", owner_user_id=user_id, agent_id=agent_id
    )
    call_id = f"call_{uuid4().hex}"
    payload = {"document": "x" * document_chars + "END_OF_DOCUMENT", "status": "ok"}
    if kind == "mcp":
        payload["_meta"] = {"business": BUSINESS_META_MARKER}
        payload[LONG_BUSINESS_KEY] = ORDINAL_VALUE + "y" * document_chars
    root_call_id = f"root_{uuid4().hex}"
    set_full_context_fixture(None, tenant, user_id, agent_id=agent_id)
    requests = []
    request_context = RuntimeContext(memory_enabled=False, interactive_client=True)
    try:
        async with (
            _source_tool(kind, payload, monkeypatch, owned_agent_runtime, requests) as (
                tool,
                path,
                expected,
                arguments,
            ),
            standalone_conversation_writer(
                conversation_id=conversation.id,
                call_id=root_call_id,
                parent_call_id=None,
                user_id=user_id,
                message_id=None,
                agent_id=agent_id,
            ) as run,
        ):
            assert run is not None
            with bind_response_root(root_call_id):
                assert tool.cache == "never"
                if kind == "mcp":
                    async with (await get_database()).async_session_factory() as session, session.begin():
                        await record_integration_failure(
                            session,
                            user_id=user_id,
                            agent_id=agent_id,
                            entry_id=f"mcp:{tool.mcp_config.server_id}",
                            reason="not_connected",
                            conversation_id=conversation.id,
                        )
                manager = ToolManager("MainAgent")
                manager.register_tool(tool)
                context = ExecutionContext(
                    call_id=root_call_id,
                    conversation_id=conversation.id,
                    tenant_id=tenant,
                    user_id=user_id,
                    conversation_history=[],
                    verbose=True,
                )
                context.root_call_id = context.call_id
                context.active_model = MODEL
                executor = ToolExecutor(
                    tool_manager=manager,
                    memory_manager=ConversationMemoryManager(),
                    agent_name="MainAgent",
                    agent_id=agent_id if kind == "mcp_resource" else None,
                )
                events = [
                    event
                    async for event in executor.execute(
                        context=context,
                        request_context=request_context,
                        tool_calls=[
                            {
                                "id": call_id,
                                "type": "function",
                                "function": {"name": tool.name, "arguments": json.dumps(arguments)},
                            }
                        ],
                    )
                ]
                assert any(event.type == EventType.END and event.call_id == call_id for event in events), json.dumps(
                    [(event.type, event.content) for event in events], default=str
                )
                if document_chars > MAX_TOOL_EVENT_CONTENT_CHARS:
                    terminal = next(
                        event for event in events if event.type == EventType.END and event.call_id == call_id
                    )
                    public_result = terminal.content["result"]
                    assert public_result["truncated"] is True
                    assert len(public_result["preview"]) == MAX_TOOL_EVENT_CONTENT_CHARS
                await drain_background_tasks()
                persisted = await ConversationService.get_execution_response_by_call_id(conversation.id, call_id)
                assert persisted is not None, json.dumps([(event.type, event.content) for event in events], default=str)
                assert persisted.status == "completed", persisted.output_data
                if expected is not None:
                    assert persisted.output_data == expected
                else:
                    assert persisted.output_data["type"] == "mcp_tool_result"
                    assert persisted.output_data["result"]["structuredContent"] == payload
                    assert json.loads(persisted.output_data["result"]["content"][0]["text"]) == payload
                    assert persisted.output_data["result"]["content"][1]["data"] == MCP_IMAGE_DATA
                live = next(
                    message
                    for message in context.conversation_history
                    if message.get("tool_call_id") == call_id and message.get("role") == "tool"
                )
                assert live["content"] == format_tool_response_content(persisted)
                [fitted] = fit_tool_messages_to_model([live], model=MODEL)
                budget = tool_result_budget_tokens(MODEL)
                assert count_tool_message_tokens(fitted, model=MODEL) <= budget
                if document_chars > 400_000:
                    assert json.loads(fitted["content"])["retrieval"]["cache_id"] == call_id
                else:
                    assert fitted["content"] == live["content"]
                runtime = build_tool_runtime_context(
                    call_id=f"hydrate_{uuid4().hex}",
                    conversation_id=conversation.id,
                    parent_call_id=context.call_id,
                    root_call_id=context.root_call_id,
                    agent_id=agent_id,
                    tenant_id=tenant,
                    user_id=user_id,
                    result_model=MODEL,
                    result_budget_tokens=budget,
                )
                if kind == "mcp":
                    async with (await get_database()).async_session_factory() as session:
                        assert (
                            await session.scalar(
                                text(
                                    "SELECT count(*) FROM integration_failure_ledger "
                                    "WHERE user_id=:user AND agent_id=:agent AND entry_id=:entry"
                                ),
                                {"user": user_id, "agent": agent_id, "entry": f"mcp:{tool.mcp_config.server_id}"},
                            )
                            == 0
                        )
                if kind in {"mcp", "mcp_resource"}:
                    from agentflow_core.tools.execution_safety import conversation_untrusted_sources

                    sources = await conversation_untrusted_sources(conversation.id)
                    assert [(source.tool_name, source.content_trust) for source in sources] == [
                        (tool.name, "untrusted_external")
                    ]
                    if kind == "mcp_resource":
                        assert tool.source == "system"
                    image_page = await get_cached_result(
                        call_id,
                        path="contents[1].blob" if kind == "mcp_resource" else "result.content[1].data",
                        start_char=0,
                        runtime=runtime,
                    )
                    assert image_page["text"] == MCP_IMAGE_DATA
                    assert MCP_IMAGE_DATA not in live["content"]
                    assert UI_META_MARKER in json.dumps(persisted.output_data)
                    assert UI_META_MARKER not in live["content"]
                    if kind == "mcp":
                        business = await get_cached_result(
                            call_id, path="result.structuredContent._meta", runtime=runtime
                        )
                        assert business["value"] == {"business": BUSINESS_META_MARKER}
                        if document_chars == 100:
                            assert BUSINESS_META_MARKER in live["content"]
                    list_path = "contents" if kind == "mcp_resource" else "result.content"
                    filtered = await get_cached_result(call_id, path=list_path, query=UI_META_MARKER, runtime=runtime)
                    assert filtered["total_matches"] == 0
                    meta_paths = (
                        ["contents[0]._meta", "contents[1]._meta"]
                        if kind == "mcp_resource"
                        else [
                            "result._meta",
                            "result.content[0]._meta",
                            "result.content[1]._meta",
                            "result.content[2]._meta",
                            "result.content[2].resource._meta",
                        ]
                    )
                    for meta_path in meta_paths:
                        with pytest.raises(ToolError) as denied:
                            await get_cached_result(call_id, path=meta_path, runtime=runtime)
                        assert denied.value.error_type == "CachedResultPathInvalid"
                    # Actual default retrieval can become a paged object; every continuation is model-facing too.
                    default = await get_cached_result(call_id, runtime=runtime)
                    defaults = [default]
                    while isinstance(default, dict) and default.get("next_offset") is not None:
                        default = await get_cached_result(call_id, offset=default["next_offset"], runtime=runtime)
                        defaults.append(default)
                    for default in defaults:
                        assert UI_META_MARKER not in tool_result_to_json_string(
                            default, tool_name="get_cached_result", tool_call_id="default_retrieval"
                        )
                    manager.register_tool(get_cached_result.get())
                    cache_call_id = f"call_{uuid4().hex}"
                    [
                        event
                        async for event in executor.execute(
                            context=context,
                            request_context=request_context,
                            tool_calls=[
                                {
                                    "id": cache_call_id,
                                    "type": "function",
                                    "function": {
                                        "name": "get_cached_result",
                                        "arguments": json.dumps({"cache_id": call_id}),
                                    },
                                }
                            ],
                        )
                    ]
                    await drain_background_tasks()
                    cache_part = await ConversationService.get_execution_response_by_call_id(
                        conversation.id, cache_call_id
                    )
                    assert cache_part.status == "completed", cache_part.output_data
                    assert UI_META_MARKER not in json.dumps(cache_part.output_data)
                    cache_live = next(
                        message
                        for message in context.conversation_history
                        if message.get("role") == "tool" and message.get("tool_call_id") == cache_call_id
                    )
                    assert UI_META_MARKER not in cache_live["content"]
                    assert cache_live["content"] == format_tool_response_content(cache_part)
                    root_history = await rebuild(conversation.id)
                    cache_replayed = next(
                        message
                        for message in root_history
                        if message.get("role") == "tool" and message.get("tool_call_id") == cache_call_id
                    )
                    assert cache_replayed["content"] == cache_live["content"]
                    assert UI_META_MARKER not in cache_replayed["content"]
                    parts = await ConversationService.get_conversation_parts(conversation.id, limit=None)
                    scoped_history = build_sub_agent_scoped_history(parts)
                    for history in (root_history, scoped_history):
                        replayed = next(
                            message
                            for message in history
                            if message.get("role") == "tool" and message.get("tool_call_id") == call_id
                        )
                        assert UI_META_MARKER not in replayed["content"]
                        assert replayed[TOOL_IMAGE_BLOCKS_KEY] == live[TOOL_IMAGE_BLOCKS_KEY]
                        live_pixels = await append_view_images([live], model=MODEL, conversation_id=conversation.id)
                        replay_pixels = await append_view_images(
                            [replayed], model=MODEL, conversation_id=conversation.id
                        )
                        assert live_pixels[-1]["content"] == replay_pixels[-1]["content"]
                        assert any(part["type"] == "image_url" for part in live_pixels[-1]["content"])

                    if document_chars == 100 and kind == "mcp":
                        model_value = json.loads(live["content"])
                        assert model_value["result"]["structuredContent"] == payload
                        assert model_value["result"]["content"][0]["text"] == "[See structuredContent.]"
                        assert model_value["content_trust"] == "untrusted_external"
                selector = {"path": path}
                if document_chars > 400_000 and kind in {"mcp", "mcp_resource"}:
                    cuts = json.loads(fitted["content"])["truncations"]
                    pending = deque((cut, None) for cut in cuts)
                    visited = set()
                    document_selector = None
                    ordinal_values = []
                    while pending:
                        cut, offset = pending.popleft()
                        cut_selector = {"path": cut["path"]} if "path" in cut else {"path_indices": cut["path_indices"]}
                        key = (json.dumps(cut_selector, sort_keys=True), offset)
                        if key in visited:
                            continue
                        visited.add(key)
                        cut_page = await get_cached_result(call_id, **cut_selector, offset=offset, runtime=runtime)
                        assert UI_META_MARKER not in json.dumps(cut_page)
                        if cut_page["kind"] == "text":
                            if cut_page["total_chars"] == len(payload["document"]):
                                assert payload["document"].startswith(cut_page["text"])
                                document_selector = cut_selector
                            if "path_indices" in cut and cut_page["total_chars"] == len(payload[LONG_BUSINESS_KEY]):
                                assert cut_page["text"] == payload[LONG_BUSINESS_KEY][: len(cut_page["text"])]
                                ordinal_values.append(ORDINAL_VALUE)
                        pending.extend((child, None) for child in cut_page.get("truncations", []))
                        if cut_page.get("next_offset") is not None:
                            pending.append((cut, cut_page["next_offset"]))
                    assert document_selector is not None, cuts
                    selector = document_selector
                    if kind == "mcp":
                        assert ORDINAL_VALUE in ordinal_values
                recovered = []
                start = 0
                while start is not None:
                    page = await get_cached_result(call_id, **selector, start_char=start, runtime=runtime)
                    assert (
                        count_tool_message_tokens(
                            {
                                "role": "tool",
                                "name": "get_cached_result",
                                "tool_call_id": runtime.execution.call_id,
                                "content": dumps_tool_message(page),
                            },
                            model=MODEL,
                        )
                        <= budget
                    )
                    recovered.append(page["text"])
                    following = page["next_start_char"]
                    assert following is None or following > start
                    start = following
                assert "".join(recovered) == payload["document"]
                if kind == "mcp_resource":
                    record = next(
                        server for server in await McpService.list_servers() if server.name == arguments["server"]
                    )
                    assert record is not None
                    await McpService.update_server(record.id, available=False)
                    request_count = len(requests)
                    second_id = f"call_{uuid4().hex}"
                    [
                        event
                        async for event in executor.execute(
                            context=context,
                            request_context=request_context,
                            tool_calls=[
                                {
                                    "id": second_id,
                                    "type": "function",
                                    "function": {"name": tool.name, "arguments": json.dumps(arguments)},
                                }
                            ],
                        )
                    ]
                    await drain_background_tasks()
                    revoked = await ConversationService.get_execution_response_by_call_id(conversation.id, second_id)
                    assert revoked.status == "failed", revoked.output_data
                    assert "MCP_SERVER_NOT_CONNECTED" in json.dumps(revoked.output_data)
                    assert len(requests) == request_count
                await drain_background_tasks()
                assert await settle_conversation_run(run_id=run.id, status="completed") is None
    finally:
        await drain_background_tasks()
        await ConversationService.delete_conversation(conversation.id)
        clear_context()
