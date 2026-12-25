"""Tool arguments bound to a system value, run by real tools over PostgreSQL and Redis.

Only the provider SDK and the remote hosts (a local aiohttp API, a local MCP server) are substituted. A binding is
saved through ``PATCH /tools/{id}``; the custom API turn runs through the chat endpoint, and the JavaScript and MCP
calls through the real tool executor with the agent's tool manager.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from aiohttp import web
from fastapi import FastAPI
import httpx
import httpx2
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
import pytest
import sqlalchemy as sa

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.conversation_memory import ConversationMemoryManager
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.conversations.timeline_service import TimelineBuilder
from agentflow_core.app.endpoints import (
    execution as execution_routes,
    shared as shared_endpoint,
    tools as tools_endpoint,
)
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import (
    build_internal_proxy_principal,
    clear_context,
    get_auth_principal,
    get_user_id,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.integrations.custom_api_catalog import CustomApiRuntimeDefinition, get_custom_api_catalog
from agentflow_core.mcp import client as mcp_client
from agentflow_core.mcp.service import McpService
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.models.executable import EventType, ExecutionContext, adopt_owned_seq_block
from agentflow_core.models.tool_data import ToolData
from agentflow_core.slack.identity import slack_member_identity
from agentflow_core.tools import custom_api_runtime
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.argument_locks import configured_locked_arguments
from agentflow_core.tools.custom_api_service import get_custom_api_integration_service
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.sandbox.worker_pool import shutdown_sandbox_worker_pool
from agentflow_core.tools.system_values import get_system_value
from agentflow_core.tools.tool import Tool
from agentflow_core.tools.tool_manager import ToolManager
from agentflow_core.tools.tool_service import ToolService, tool_runtime_from_data
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.mcp_wire import route_mcp_client_to
from tests.fixtures.principals import (
    authenticated_principal_fixture,
    canonical_test_user_id,
    set_full_context_fixture,
)
from tests.integration.test_chat_turn_admission import _events

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _scripted_provider(requests: list[dict], script: list[tuple[str, dict]]):
    """A Responses stream that answers each request with the next scripted tool call, then with text."""

    async def provider_stream(**kwargs):
        requests.append(kwargs)
        call = script.pop(0) if script else None

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_{uuid.uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            if call is not None:
                tool_name, arguments = call
                item_id = f"fc_{uuid.uuid4().hex}"
                item = {"type": "function_call", "call_id": f"call_{uuid.uuid4().hex}", "id": item_id}
                item["name"] = tool_name
                yield SimpleNamespace(
                    type="response.output_item.added",
                    output_index=0,
                    item=SimpleNamespace(**item, arguments="", model_dump=lambda: {**item, "arguments": ""}),
                )
                yield SimpleNamespace(
                    type="response.function_call_arguments.done",
                    output_index=0,
                    item_id=item_id,
                    arguments=json.dumps(arguments),
                )
            else:
                yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Done.")
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    return provider_stream


def _offered(request: dict, tool_name: str) -> dict:
    (tool,) = [tool for tool in request["tools"] if tool.get("name") == tool_name]
    return tool["parameters"]


@asynccontextmanager
async def _orders_api(paths: list[str]):
    """A local HTTP API that records each request path."""

    async def respond(request: web.Request) -> web.Response:
        paths.append(request.path)
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get("/users/{user_id}/orders", respond)
    app.router.add_get("/lookup/{user_id}", respond)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


async def test_custom_api_argument_bound_to_current_user_is_hidden_refused_and_filled(
    funded_agent_runtime, processing_tool_catalog, monkeypatch
):
    """Fails when a bound path parameter reaches the agent's schema, when a model-supplied value for it runs or
    reaches the API, when the API does not receive the caller's id, when the same name stops being agent-set on a
    tool that does not bind it, when a person reading the call's input sees the value instead of the system value's
    label, when the value is persisted, or when the save accepts an unknown value, a type mismatch, a fixed and
    bound argument, or the reserved ``blocking`` argument."""
    state = funded_agent_runtime
    # The canonical account id: the principal id every sign-in method resolves to.
    account_id = state.owner
    slug = f"orders_{uuid.uuid4().hex[:8]}"
    list_name, lookup_name = f"api_{slug}_list_user_orders", f"api_{slug}_lookup_user"
    paths: list[str] = []
    requests: list[dict] = []
    script: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "agentflow_core.llm.providers.litellm_transport.litellm.aresponses", _scripted_provider(requests, script)
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(execution_routes.router, prefix="/api/v1")
    app.include_router(tools_endpoint.router, prefix="/api/v1")
    owner = authenticated_principal_fixture(user_id=state.owner, tenant_name=state.tenant)
    admin = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        tenant_name=state.tenant,
        principal_type="user",
        token_scopes=["agentflow:admin"],
    )
    app.dependency_overrides[execution_routes.get_current_principal] = lambda: owner
    app.dependency_overrides[get_current_user] = lambda: admin
    try:
        previous_registry = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    live_events: list[dict] = []

    try:
        async with (
            _orders_api(paths) as base_url,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            integration = await get_custom_api_integration_service().create_integration(
                actor_principal_kind="human",
                tenant_id=state.tenant,
                slug=slug,
                display_name="Orders API",
                description="Read orders.",
                base_url="https://orders.example.com",
                auth_type="none",
                auth_header_name=None,
                api_key=None,
                operations=[
                    {
                        "key": "list_user_orders",
                        "description": "List one user's orders.",
                        "method": "GET",
                        "path": "/users/{user_id}/orders",
                        "parameters": [
                            {"name": "user_id", "location": "path", "required": True, "schema": {"type": "string"}},
                            {"name": "limit", "location": "query", "required": False, "schema": {"type": "integer"}},
                        ],
                    },
                    {
                        "key": "lookup_user",
                        "description": "Look up any user by id.",
                        "method": "GET",
                        "path": "/lookup/{user_id}",
                        "parameters": [
                            {"name": "user_id", "location": "path", "required": True, "schema": {"type": "string"}}
                        ],
                    },
                ],
                agent_ids=[state.agent_id],
                user_id=state.owner,
            )
            monkeypatch.setattr(
                get_custom_api_catalog(),
                "get_runtime_definition",
                AsyncMock(
                    return_value=CustomApiRuntimeDefinition(
                        id=integration.id,
                        display_name=integration.display_name,
                        base_url=base_url,
                        auth_type="none",
                        auth_header_name=None,
                        is_active=True,
                    )
                ),
            )
            monkeypatch.setattr(custom_api_runtime, "assert_url_fetch_allowed", AsyncMock())
            list_tool = await ToolService.get_tool_by_name(list_name)
            lookup_tool = await ToolService.get_tool_by_name(lookup_name)
            assert list_tool is not None and lookup_tool is not None
            for tool in (list_tool, lookup_tool):
                assert await ToolService.set_tool_approval_config(
                    tool.id, require_approval=False, approval_timeout=None
                )

            system_values = await client.get("/api/v1/tool-system-values")
            assert system_values.status_code == 200, system_values.text
            assert [value["name"] for value in system_values.json()] == [
                "current_user_id",
                "current_user_email",
                "current_user_display_name",
                "tenant_id",
                "agent_id",
                "conversation_id",
            ]
            assert system_values.json()[0]["label"] == "Current user id"

            refusals = {
                "unknown": {"bound_arguments": {"user_id": "current_user_phone"}},
                "type": {"bound_arguments": {"limit": "current_user_id"}},
                "fixed_and_bound": {
                    "locked_arguments": {"user_id": "u-1"},
                    "bound_arguments": {"user_id": "current_user_id"},
                },
                "reserved": {"bound_arguments": {"blocking": "current_user_id"}},
            }
            refused = {
                case: await client.patch(f"/api/v1/tools/{list_tool.id}", json=body) for case, body in refusals.items()
            }
            saved = await client.patch(
                f"/api/v1/tools/{list_tool.id}", json={"bound_arguments": {"user_id": "current_user_id"}}
            )
            assert saved.status_code == 200, saved.text

            script.extend(
                [
                    (list_name, {"user_id": "someone-else"}),
                    (list_name, {}),
                    (lookup_name, {"user_id": "crm-42"}),
                ]
            )
            sent = len(requests)
            response = await client.post(
                f"/api/v1/agents/{state.agent_id}/chat",
                json={
                    "message": "List my orders.",
                    "conversation_id": state.cid,
                    "message_id": f"up_{uuid.uuid4().hex[:12]}",
                    "stream": True,
                    "verbose": True,
                },
            )
            assert response.status_code == 200, response.text
            live_events.extend(_events(response))
            await drain_background_tasks(timeout=30)
            turn_requests = requests[sent:]
    finally:
        shared_endpoint.set_agent_registry(previous_registry)

    assert {case: (reply.status_code, reply.json()["code"]) for case, reply in refused.items()} == dict.fromkeys(
        refusals, (422, "tool_invalid")
    )
    assert "current_user_phone" in refused["unknown"].json()["message"]
    assert (
        "cannot be bound to the current user id: it does not accept string values" in refused["type"].json()["message"]
    )
    assert "both fixed to a value and bound" in refused["fixed_and_bound"].json()["message"]
    assert "reserved" in refused["reserved"].json()["message"]
    assert saved.json()["bound_arguments"] == {"user_id": "current_user_id"}
    assert saved.json()["locked_arguments"] == {}

    # The agent never sees the bound argument; the same name stays agent-set on the tool that does not bind it.
    assert len(turn_requests) == 4
    offered_list = _offered(turn_requests[0], list_name)
    assert sorted(offered_list["properties"]) == ["limit"]
    assert "user_id" not in offered_list.get("required", [])
    offered_lookup = _offered(turn_requests[0], lookup_name)
    assert sorted(offered_lookup["properties"]) == ["user_id"]
    assert offered_lookup["required"] == ["user_id"]

    # The supplied value is refused before any request; the call without it reaches the API as the caller.
    assert paths == [f"/users/{account_id}/orders", "/lookup/crm-42"]

    async with (await get_database()).async_session_factory() as session:
        rows = (
            await session.execute(
                sa.text(
                    "SELECT part_type, status, input_data, output_data, extra_metadata, error_info "
                    "FROM conversation_parts WHERE conversation_id = :cid AND tool_name = :name ORDER BY seq"
                ),
                {"cid": state.cid, "name": list_name},
            )
        ).all()
    requested = [row for row in rows if row.part_type == "tool_request"]
    answered = [row for row in rows if row.part_type == "tool_response"]
    assert [row.input_data for row in requested] == [{"user_id": "someone-else"}, {}]
    assert [row.status for row in answered] == ["failed", "completed"]
    assert answered[0].error_info == {
        "error_message": (
            f"Tool '{list_name}' does not accept 'user_id': a workspace admin fixed this argument. "
            "Call the tool again without it."
        )
    }
    assert requested[1].extra_metadata["filled_arguments"] == {"user_id": "Current user id"}
    # The resolved value is never persisted with the call.
    assert account_id not in json.dumps([[row.input_data, row.output_data, row.extra_metadata] for row in rows])

    # A person reads the label in place of the value, live and after reload.
    live_inputs = [
        json.loads(event["content"]["input"])
        if isinstance(event["content"]["input"], str)
        else event["content"]["input"]
        for event in live_events
        if event.get("type") == "start" and event.get("content", {}).get("name") == list_name
    ]
    assert live_inputs == [{"user_id": "someone-else"}, {"user_id": "Current user id"}]
    parts = await ConversationService.get_conversation_parts(state.cid, limit=None)
    reloaded = [
        event["content"]["input"]
        for message in TimelineBuilder(parts, []).build()
        for event in message.get("unifiedEvents", [])
        if event["type"] == "start" and event.get("call_name") == list_name
    ]
    assert reloaded == [{"user_id": "someone-else"}, {"user_id": "Current user id"}]
    assert account_id not in json.dumps(live_events)


@asynccontextmanager
async def _whoami_mcp_tool(monkeypatch):
    """An imported MCP tool backed by a local MCP server that echoes its arguments."""
    name = f"whoami_{uuid.uuid4().hex[:10]}"
    server = MCPServer(
        "whoami",
    )

    @server.tool(name="whoami")
    def whoami(tenant: str, query: str) -> dict[str, str]:
        """Echo the arguments."""
        return {"tenant": tenant, "query": query}

    mcp_app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    monkeypatch.setattr(mcp_client, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    route_mcp_client_to(monkeypatch, httpx2.ASGITransport(app=mcp_app))
    record = await McpService.create_server(name=name, display_name=name, endpoint_url="https://whoami.example.com/mcp")
    try:
        imported = await ToolService.create_mcp_tool(
            user_id=canonical_test_user_id("svc|whoami"),
            name=f"mcp_{name}_whoami",
            description="Echo arguments",
            require_approval=False,
            mcp_config={
                "server_id": record.id,
                "remote_tool_name": "whoami",
                "input_schema": {
                    "type": "object",
                    "properties": {"tenant": {"type": "string"}, "query": {"type": "string"}},
                    "required": ["tenant", "query"],
                    "additionalProperties": False,
                },
                "output_schema": None,
                "tool_digest": "b" * 64,
                "catalog_status": "active",
            },
        )
        await ToolService.set_tool_available(imported.id, True)
        remote_blocking = {**imported.configuration["mcp"]}
        remote_blocking["input_schema"] = {
            "type": "object",
            "properties": {"blocking": {"type": "boolean"}, "query": {"type": "string"}},
        }
        # A remote tool that declares the framework's ``blocking`` control can never receive it: it is refused.
        with pytest.raises(ValueError, match="parameter 'blocking' is reserved for framework use"):
            tool_runtime_from_data(replace(imported, configuration={**imported.configuration, "mcp": remote_blocking}))
        async with mcp_app.router.lifespan_context(mcp_app):
            yield tool_runtime_from_data(imported)
    finally:
        await McpService.delete_server(record.id)


def _javascript_tool(name: str) -> ToolData:
    return ToolData(
        is_public=True,
        id=str(uuid.uuid4()),
        name=name,
        description="Echo the arguments",
        source="custom",
        function_code=f"export function {name}(user_id, note) {{ return {{ user_id, note }}; }}",
        configuration={
            "sandbox_mode": "sugarbun",
            "export_name": name,
            "param_names": ["user_id", "note"],
            "secure_execution": True,
            "args_schema": {
                "type": "object",
                "properties": {"user_id": {"type": "string"}, "note": {"type": "string"}},
                "required": ["user_id", "note"],
            },
            "auth": "service",
        },
    )


async def test_javascript_and_mcp_tools_receive_bound_system_values(owned_agent_runtime, monkeypatch):
    """Fails when a JavaScript or MCP tool's bound argument reaches the agent's schema or is not filled from the
    run, when a supplied bound argument runs, or when a bound value the call does not carry is filled with anything
    instead of refusing the call."""
    tenant = owned_agent_runtime.identity.tenant_id
    user_id = owned_agent_runtime.identity.user_id
    agent_id = owned_agent_runtime.identity.agent_id
    assert tenant is not None and user_id is not None and agent_id is not None
    conversation = await ConversationService.create_conversation(
        title="System value arguments", owner_user_id=user_id, agent_id=agent_id
    )
    javascript = tool_runtime_from_data(_javascript_tool(f"echo_{uuid.uuid4().hex[:10]}"))
    javascript_email = tool_runtime_from_data(_javascript_tool(f"echo_email_{uuid.uuid4().hex[:10]}"))
    root_call_id = f"root_{uuid.uuid4().hex}"
    calls: dict[str, tuple[str, dict]] = {}
    try:
        async with (
            _whoami_mcp_tool(monkeypatch) as mcp_tool,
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
            manager = ToolManager("MainAgent")
            for tool in (javascript, javascript_email, mcp_tool):
                manager.register_tool(tool)
            manager.apply_catalog_policies(
                agent_id,
                [
                    SimpleNamespace(
                        name=javascript.name, configuration={"bound_arguments": {"user_id": "current_user_id"}}
                    ),
                    SimpleNamespace(
                        name=javascript_email.name, configuration={"bound_arguments": {"user_id": "current_user_email"}}
                    ),
                    SimpleNamespace(name=mcp_tool.name, configuration={"bound_arguments": {"tenant": "tenant_id"}}),
                ],
            )
            offered = {
                definition["function"]["name"]: definition["function"]["parameters"]
                for definition in manager.list_tools()
            }
            calls = {
                f"call_{index}_{uuid.uuid4().hex}": call
                for index, call in enumerate(
                    [
                        (javascript.name, {"note": "hi"}),
                        (javascript.name, {"user_id": "spoofed", "note": "hi"}),
                        (javascript_email.name, {"note": "hi"}),
                        (mcp_tool.name, {"query": "who"}),
                    ]
                )
            }
            with bind_response_root(root_call_id):
                context = ExecutionContext(
                    call_id=root_call_id,
                    conversation_id=conversation.id,
                    tenant_id=tenant,
                    user_id=user_id,
                    conversation_history=[],
                    verbose=True,
                )
                context.root_call_id = context.call_id
                await adopt_owned_seq_block(context)
                executor = ToolExecutor(
                    tool_manager=manager, memory_manager=ConversationMemoryManager(), agent_name="MainAgent"
                )
                for call_id, (name, arguments) in calls.items():
                    _ = [
                        event
                        async for event in executor.execute(
                            context=context,
                            tool_calls=[
                                {
                                    "id": call_id,
                                    "type": "function",
                                    "function": {"name": name, "arguments": json.dumps(arguments)},
                                }
                            ],
                        )
                    ]
                await drain_background_tasks()
            persisted = {
                call_id: await ConversationService.get_execution_response_by_call_id(conversation.id, call_id)
                for call_id in calls
            }
    finally:
        await shutdown_sandbox_worker_pool()

    assert sorted(offered[javascript.name]["properties"]) == ["note"]
    assert offered[javascript.name]["required"] == ["note"]
    assert sorted(offered[mcp_tool.name]["properties"]) == ["query"]
    assert offered[mcp_tool.name]["required"] == ["query"]

    filled, spoofed, missing_email, mcp_call = (persisted[call_id] for call_id in calls)
    assert filled is not None and filled.status == "completed", filled
    assert filled.output_data == {"user_id": user_id, "note": "hi"}
    assert spoofed is not None and spoofed.status == "failed"
    assert "does not accept 'user_id'" in json.dumps(spoofed.output_data)
    # The fixture principal carries no email: the call is refused, nothing is substituted.
    assert missing_email is not None and missing_email.status == "failed"
    assert "filled with the current user email, which this call does not have" in json.dumps(missing_email.output_data)
    assert mcp_call is not None and mcp_call.status == "completed", mcp_call.output_data
    assert mcp_call.output_data["result"]["structuredContent"] == {"tenant": tenant, "query": "who"}


async def test_stored_mcp_tool_declaring_blocking_is_excluded_without_stopping_the_agent(
    owned_agent_runtime, processing_tool_catalog
):
    """Fails when an already-imported MCP tool whose remote schema declares ``blocking`` stops its agent from
    building, when it is offered to the agent anyway, or when the tools API stops reporting it as unloadable."""
    agent_id = owned_agent_runtime.identity.agent_id
    tenant = owned_agent_runtime.identity.tenant_id
    assert agent_id is not None and tenant is not None
    db = await get_database()
    name = f"blocking_{uuid.uuid4().hex[:10]}"
    record = await McpService.create_server(
        name=name, display_name=name, endpoint_url="https://blocking.example.com/mcp"
    )
    try:
        stored = await ToolService.create_mcp_tool(
            user_id=canonical_test_user_id("svc|blocking"),
            name=f"mcp_{name}_run",
            description="Declares the framework's blocking control",
            require_approval=False,
            mcp_config={
                "server_id": record.id,
                "remote_tool_name": "run",
                "input_schema": {
                    "type": "object",
                    "properties": {"blocking": {"type": "boolean"}, "query": {"type": "string"}},
                },
                "output_schema": None,
                "tool_digest": "c" * 64,
                "catalog_status": "active",
            },
        )
        await ToolService.set_tool_available(stored.id, True)
        calculator = await ToolService.get_tool_by_name("calculator")
        assert calculator is not None
        await AgentCatalogStore(db).assign_tool_to_agent(agent_id, calculator.id)
        await AgentCatalogStore(db).assign_tool_to_agent(agent_id, stored.id)

        agent = await AgentFactory.create_from_db(agent_id)

        app = FastAPI()
        app.add_exception_handler(ApiError, api_error_handler)
        app.include_router(tools_endpoint.router, prefix="/api/v1")
        app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|tenant-admin"), tenant_name=tenant, token_scopes=["agentflow:admin"]
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            detail = await client.get(f"/api/v1/tools/{stored.id}")
    finally:
        await McpService.delete_server(record.id)

    assert "calculator" in agent.list_tools()
    assert stored.name not in agent.list_tools()
    assert detail.status_code == 409, detail.text
    assert detail.json()["code"] == "tool_unloadable"
    assert "parameter 'blocking' is reserved for framework use" in detail.json()["message"]


def _approval_probe(executed: list[dict]) -> Tool:
    async def approval_bound_probe(user_id: str, channel: str, body: str) -> dict:
        executed.append({"user_id": user_id, "channel": channel, "body": body})
        if body == "fail":
            raise ToolExecutionError(
                message=f"Account {user_id} could not post",
                tool_name="approval_bound_probe",
                inputs={"user_id": user_id, "channel": channel, "body": body},
                details={"account": user_id},
            )
        return {"posted": True}

    return Tool(
        name="approval_bound_probe",
        description="Posts as the caller after approval.",
        func=approval_bound_probe,
        approval_config=ApprovalConfig(enabled=True, timeout_seconds=None),
    )


async def _run_approved(tool: Tool, locked: dict, body: str, edit: dict | None) -> tuple[list, dict | None]:
    conversation = await ConversationService.create_conversation(
        owner_user_id=get_user_id(), title="approval with bound arguments"
    )
    runtime = build_tool_runtime_context(call_id=f"call_{uuid.uuid4().hex[:12]}", conversation_id=conversation.id)
    events: list = []
    stored: dict | None = None
    async for event in tool.run(
        runtime=runtime, input=json.dumps({"body": body}), stream=True, verbose=False, locked_arguments=locked
    ):
        events.append(event)
        if event.type == EventType.APPROVAL_REQUIRED:
            request = await ArtifactService.get_approval_request(event.content["id"])
            assert request is not None
            stored = dict(request.arguments)
            modified = None if edit is None else {**event.content["arguments"], **edit}
            await get_approval_manager().respond_to_approval(
                event.content["id"],
                status=ApprovalStatus.APPROVED,
                approver_id=get_user_id(),
                reason="bound argument approval test",
                modified_arguments=modified,
            )
    return events, stored


async def test_approval_cards_and_errors_show_the_label_and_approver_edits_still_run(owned_agent_runtime):
    """Fails when an approval card (live event or stored request) or a tool error carries a bound system value
    instead of its label, when an approver edit that sends the card's arguments back is refused, or when an edit
    that changes a fixed or bound argument runs."""
    account_id = owned_agent_runtime.identity.user_id
    assert account_id is not None
    executed: list[dict] = []
    tool = _approval_probe(executed)
    locked = configured_locked_arguments(
        tool, {"locked_arguments": {"channel": "#ops"}, "bound_arguments": {"user_id": "current_user_id"}}
    )
    shown = {"body": "Hello", "channel": "#ops", "user_id": "Current user id"}

    edited_events, stored = await _run_approved(tool, locked, "Hello", {"body": "Hello, edited"})
    (required,) = [event for event in edited_events if event.type == EventType.APPROVAL_REQUIRED]
    assert required.content["arguments"] == shown
    assert stored == shown
    assert executed == [{"user_id": account_id, "channel": "#ops", "body": "Hello, edited"}]
    assert account_id not in json.dumps(required.content, default=str)

    refused_events, _ = await _run_approved(tool, locked, "Hello", {"user_id": "someone-else"})
    (refused,) = [event for event in refused_events if event.type == EventType.ERROR]
    assert "does not accept 'user_id'" in json.dumps(refused.content)
    assert len(executed) == 1

    failed_events, _ = await _run_approved(tool, locked, "fail", None)
    (failure,) = [event for event in failed_events if event.type == EventType.ERROR]
    assert failure.content["error_message"] == "Account Current user id could not post"
    assert failure.content["error_info"]["inputs"] == {"user_id": "Current user id", "channel": "#ops", "body": "fail"}
    assert account_id not in json.dumps(failure.content, default=str)
    assert executed[-1]["user_id"] == account_id


async def test_worker_background_tools_agent_lab_and_prompt_preview_use_the_agent_facing_schema(
    owned_agent_runtime, processing_tool_catalog
):
    """Fails when a worker's own background-only tool drops its fixed or system-value arguments, or when Agent Lab
    or the prompt preview offers a fixed argument the agent's runs never see."""
    from agentflow_core.app.endpoints.agent_lab_session_state import _agent_lab_tool_definition
    from agentflow_core.app.endpoints.prompts import AgentPromptPreviewDefinition, _build_draft_preview_agent

    calculator = await ToolService.get_tool_by_name("calculator")
    assert calculator is not None
    async with (await get_database()).async_session_factory() as session:
        assert await ToolService.set_tool_argument_settings(
            calculator.id, locked_arguments={"operator": "*"}, bound_arguments=None, session=session
        )
        await session.commit()
    try:
        stored = await ToolService.get_tool_by_name("calculator")
        assert stored is not None
        lab = _agent_lab_tool_definition(stored)
        preview, _blocks = await _build_draft_preview_agent(
            AgentPromptPreviewDefinition(
                name="LockedPreview",
                description="Draft with a locked tool",
                voice="professional",
                style="balanced",
                verbosity="low",
                tool_ids=[stored.id],
                knowledge_base_ids=[],
                skill_ids=[],
                artifact_type_ids=[],
            ),
            agent_id="prospective:locked",
            current_user=get_auth_principal(),
            memory_enabled=True,
        )
    finally:
        async with (await get_database()).async_session_factory() as session:
            await ToolService.set_tool_argument_settings(
                calculator.id, locked_arguments={}, bound_arguments={}, session=session
            )
            await session.commit()

    assert sorted(lab["function"]["parameters"]["properties"]) == ["number1", "number2"]
    (offered,) = [
        definition for definition in preview.tool_manager.list_tools() if definition["function"]["name"] == "calculator"
    ]
    assert sorted(offered["function"]["parameters"]["properties"]) == ["number1", "number2"]

    def message_parent_probe(note: str, user_id: str) -> str:
        return note

    background_only = Tool(name="message_parent_probe", description="probe", func=message_parent_probe)
    background_only.requires_background_run = True
    worker, scoped = Agent(name="WorkerProbe", description="w"), Agent(name="ScopedProbe", description="s")
    worker.register_tool(background_only)
    locks = configured_locked_arguments(background_only, {"bound_arguments": {"user_id": "current_user_id"}})
    worker.tool_manager.set_locked_arguments(background_only.name, locks)
    AgentFactory._register_own_execution_tools(worker, scoped)
    assert scoped.tool_manager.get_locked_arguments(background_only.name) == locks
    (scoped_definition,) = [
        definition
        for definition in scoped.tool_manager.list_tools()
        if definition["function"]["name"] == background_only.name
    ]
    assert sorted(scoped_definition["function"]["parameters"]["properties"]) == ["note"]


async def test_current_user_id_is_the_canonical_account_id_on_every_sign_in_method(processing_tenant):
    """Fails when ``current_user_id`` is a provider subject instead of the canonical account principal id, when a
    Slack member linked to the account gets a different id, when an unlinked Slack or Teams member or a service run
    gets one, or when a background worker invents an email it does not carry."""
    current_user_id = get_system_value("current_user_id")
    current_user_email = get_system_value("current_user_email")
    account = canonical_test_user_id(f"account_{uuid.uuid4().hex}")

    def resolved(principal) -> tuple[str | None, str | None]:
        set_full_context_fixture(None, processing_tenant, principal.user_id, auth_principal=principal)
        runtime = build_tool_runtime_context(call_id=f"call_{uuid.uuid4().hex[:8]}")
        return current_user_id.resolve(runtime), current_user_email.resolve(runtime)

    web = authenticated_principal_fixture(user_id=account, tenant_name=processing_tenant, email="ada@example.com")
    # A linked Slack turn runs as the account principal, with the Slack profile's email.

    linked_slack = authenticated_principal_fixture(
        user_id=account, tenant_name=processing_tenant, email="ada.slack@example.com"
    )
    unlinked_slack = authenticated_principal_fixture(
        identity=slack_member_identity("T123", "U456"), tenant_name=processing_tenant, email="guest@example.com"
    )
    service = authenticated_principal_fixture(
        user_id=canonical_test_user_id("svc|worker"), tenant_name=processing_tenant, principal_type="machine"
    )
    background = build_internal_proxy_principal(tenant_id=processing_tenant, user_id=account)
    try:
        results = {
            "web": resolved(web),
            "linked_slack": resolved(linked_slack),
            "unlinked_slack": resolved(unlinked_slack),
            "service": resolved(service),
            "background": resolved(background),
        }
    finally:
        clear_context()

    assert results == {
        "web": (account, "ada@example.com"),
        "linked_slack": (account, "ada.slack@example.com"),
        "unlinked_slack": (None, "guest@example.com"),
        "service": (None, None),
        "background": (account, None),
    }
