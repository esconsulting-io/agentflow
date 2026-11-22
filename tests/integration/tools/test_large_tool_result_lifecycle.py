"""Real custom/MCP execution must preserve data beyond client and model previews."""

from contextlib import asynccontextmanager
import json
from unittest.mock import AsyncMock
from uuid import uuid4

from aiohttp import web
import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
import pytest

from framework.agents.conversation_memory import ConversationMemoryManager
from framework.agents.history_rebuilder import format_tool_response_content
from framework.agents.tool_executor import ToolExecutor
from framework.context.tool_context import clear_context
from framework.integrations import custom_api_runtime
from framework.integrations.custom_api_models import build_custom_api_operation_configuration
from framework.integrations.custom_api_service import CustomApiRuntimeDefinition, get_custom_api_integration_service
from framework.mcp import client as mcp_client
from framework.mcp.service import McpService
from framework.models.executable import EventType, ExecutionContext
from framework.services.agent_chat_runtime import settle_conversation_run
from framework.services.conversation_service import ConversationService
from framework.services.response_write_fences import bind_response_root, standalone_conversation_writer
from framework.services.tool_service import ToolData, ToolService, tool_runtime_from_data
from framework.tools.result_bounding import (
    count_tool_message_tokens,
    dumps_tool_message,
    fit_tool_messages_to_model,
    tool_result_budget_tokens,
)
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.sandbox.worker_pool import shutdown_sandbox_worker_pool
from framework.tools.tool import MAX_TOOL_EVENT_CONTENT_CHARS
from framework.tools.tool_manager import ToolManager
from framework.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.internal.cached_result import get_cached_result

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]
MODEL = "anthropic/claude-sonnet-4-5"


@asynccontextmanager
async def _source_tool(kind, payload, monkeypatch):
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
                id=str(uuid4()),
                name=name,
                description="Return a large document",
                source="custom",
                function_code=f"export function {name}() {{ return {result_source}; }}",
                configuration={
                    "sandbox_mode": "deno",
                    "export_name": name,
                    "param_names": [],
                    "secure_execution": True,
                    "args_schema": {"type": "object", "properties": {}},
                    "auth": "service",
                },
            )
        )
        try:
            yield tool, path, expected
        finally:
            await shutdown_sandbox_worker_pool()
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
            monkeypatch.setattr(
                get_custom_api_integration_service(), "get_runtime_definition", AsyncMock(return_value=definition)
            )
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
            yield tool, "data.document", {"status_code": 200, "data": payload}
        finally:
            await runner.cleanup()
        return
    server = FastMCP(
        "large-results",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @server.tool(name="document")
    def document() -> dict[str, str]:
        """Fixture document."""
        return payload

    app = server.streamable_http_app()
    monkeypatch.setattr(mcp_client, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    monkeypatch.setattr(
        mcp_client,
        "_create_mcp_http_client",
        lambda *, headers, timeout: httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), headers=headers, timeout=timeout
        ),
    )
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
                "output_schema": None,
                "tool_digest": "a" * 64,
                "credential_scope_policy": "tenant_required",
                "catalog_status": "active",
            },
        )
        await ToolService.set_tool_available(imported.id, True)
        async with server.session_manager.run():
            yield tool_runtime_from_data(imported), "structuredContent.document", None
    finally:
        await McpService.delete_server(record.id)


@pytest.mark.parametrize("kind", ["javascript", "javascript_text", "javascript_array", "custom_api", "mcp"])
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
    root_call_id = f"root_{uuid4().hex}"
    set_full_context_fixture(None, tenant, user_id, agent_id=agent_id)
    try:
        async with (
            _source_tool(kind, payload, monkeypatch) as (tool, path, expected),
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
                    tool_manager=manager, memory_manager=ConversationMemoryManager(), agent_name="MainAgent"
                )
                events = [
                    event
                    async for event in executor.execute(
                        context=context,
                        tool_calls=[
                            {"id": call_id, "type": "function", "function": {"name": tool.name, "arguments": "{}"}}
                        ],
                    )
                ]
                if document_chars > MAX_TOOL_EVENT_CONTENT_CHARS:
                    terminal = next(
                        event for event in events if event.type == EventType.END and event.call_id == call_id
                    )
                    public_result = terminal.content["result"]
                    assert public_result["truncated"] is True
                    assert len(public_result["preview"]) == MAX_TOOL_EVENT_CONTENT_CHARS
                await drain_background_tasks()
                persisted = await ConversationService.get_execution_response_by_call_id(conversation.id, call_id)
                assert persisted is not None, [(event.type, event.content) for event in events]
                assert persisted.status == "completed", persisted.output_data
                if expected is not None:
                    assert persisted.output_data == expected
                else:
                    assert "structuredContent" in persisted.output_data, tuple(persisted.output_data)
                    assert persisted.output_data["structuredContent"] == payload
                    assert json.loads(persisted.output_data["content"][0]["text"]) == payload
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
                recovered = []
                start = 0
                while start is not None:
                    page = await get_cached_result(call_id, path=path, start_char=start, runtime=runtime)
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
                await drain_background_tasks()
                assert await settle_conversation_run(run_id=run.id, status="completed") is None
    finally:
        await drain_background_tasks()
        await ConversationService.delete_conversation(conversation.id)
        clear_context()
