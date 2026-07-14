from __future__ import annotations

import json
import os
import uuid

import pytest

from framework.database.connection import tenant_context
from framework.mcp.client import DiscoveredMcpTool
from framework.mcp.credentials import McpCredentialRecord, headers_for_credential
from framework.mcp.models import McpServerRecord
from framework.mcp.service import McpService
from framework.models.executable import Event, EventMetadata, EventType
from framework.services.tool_service import ToolData, ToolService, tool_runtime_from_data
from framework.tools.runtime_context import build_tool_runtime_context

pytestmark = [
    pytest.mark.integration,
    pytest.mark.live,
    pytest.mark.real_api,
    pytest.mark.streaming,
    pytest.mark.skipif(
        os.getenv("AGENTFLOW_RUN_LIVE_MCP_SMOKE") != "true",
        reason="Set AGENTFLOW_RUN_LIVE_MCP_SMOKE=true to run live MCP smoke tests.",
    ),
]

MCP_DEMO_URL = "https://mcpdemo.tools/mcp"
DEEPWIKI_URL = "https://mcp.deepwiki.com/mcp"


async def _execute_discovered_tool_through_imported_runtime(
    *,
    monkeypatch: pytest.MonkeyPatch,
    endpoint_url: str,
    server_name: str,
    display_name: str,
    discovered_tool: DiscoveredMcpTool,
    tool_name: str,
    call_input: dict[str, object],
    call_id: str,
) -> tuple[ToolData, list[Event]]:
    server = McpServerRecord(
        id=str(uuid.uuid4()),
        name=server_name,
        display_name=display_name,
        description=None,
        endpoint_url=endpoint_url,
        status="active",
        allowed_credential_scopes=("tenant",),
        default_credential_scope="tenant",
    )
    saved_tools: list[ToolData] = []

    async def _save_tool(tool_data: ToolData, *, session=None) -> bool:  # noqa: ANN001
        assert session is None
        saved_tools.append(tool_data)
        return True

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        assert server_id == server.id
        return server

    async def _get_runtime_credential(*, server_id: str, credential_scope: str, user_id: str | None, session=None):  # noqa: ANN001
        assert server_id == server.id
        assert credential_scope == "tenant"
        assert user_id is None
        return McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=server.id,
            credential_scope="tenant",
            user_id=None,
            auth_type="none",
            encrypted_payload=None,
            status="active",
        )

    monkeypatch.setattr(ToolService, "_save_tool", _save_tool)
    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)

    imported = await ToolService.create_mcp_tool(
        user_id="auth0|admin",
        name=tool_name,
        description=discovered_tool.description,
        mcp_config={
            "server_id": server.id,
            "remote_tool_name": discovered_tool.remote_tool_name,
            "input_schema": discovered_tool.input_schema,
            "output_schema": discovered_tool.output_schema,
            "tool_digest": discovered_tool.digest,
            "credential_scope_policy": "tenant_required",
            "catalog_status": "active",
        },
        display_name=discovered_tool.title,
    )
    assert saved_tools == [imported]
    tool = tool_runtime_from_data(imported)

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id=(call_id) or "test_tool_run_102"),
            input=call_input,
            call_id=call_id,
            stream=True,
            verbose=True,
            approval_config_override=None,
        )
    ]
    return imported, events


def _assert_no_sensitive_event_leaks(events: list[Event]) -> None:
    public_event_surface = []
    agentflow_control_surface = []
    for event in events:
        metadata = event.metadata or EventMetadata()
        public_event_surface.append(
            {
                "content": event.content,
                "metadata": {
                    "additional_data": metadata.additional_data,
                    "content_type": metadata.content_type,
                    "description": metadata.description,
                    "display_name": metadata.display_name,
                },
                "type": event.type.value,
            }
        )
        start_input = (
            event.content.get("input") if event.type == EventType.START and isinstance(event.content, dict) else None
        )
        agentflow_control_surface.append(
            {
                "metadata": {
                    "additional_data": metadata.additional_data,
                    "content_type": metadata.content_type,
                    "description": metadata.description,
                    "display_name": metadata.display_name,
                },
                "start_input": start_input,
                "type": event.type.value,
            }
        )
    serialized_public_events = json.dumps(public_event_surface, default=str).lower()
    for forbidden_field in (
        '"authorization":',
        '"access_token":',
        '"refresh_token":',
        '"encrypted_payload":',
        '"ciphertext":',
    ):
        assert forbidden_field not in serialized_public_events

    serialized_control_surface = json.dumps(agentflow_control_surface, default=str).lower()
    for forbidden in ("authorization", "bearer ", "access_token", "refresh_token", "encrypted_payload", "ciphertext"):
        assert forbidden not in serialized_control_surface


@pytest.mark.asyncio
async def test_live_mcpdemo_return_policy_executes_through_registered_agentflow_mcp_tool_run() -> None:
    tenant_name = os.getenv("AGENTFLOW_LIVE_MCP_TENANT", "agentflow")
    server_id: str | None = None

    async with tenant_context(tenant_name):
        server = await McpService.create_server(
            name=f"retail_demo_{uuid.uuid4().hex[:8]}",
            display_name="Retail Demo Live Smoke",
            endpoint_url=MCP_DEMO_URL,
            allowed_credential_scopes=("tenant",),
            default_credential_scope="tenant",
        )
        server_id = server.id
        try:
            credential = await McpService.upsert_credential(
                server_id=server.id,
                credential_scope="tenant",
                user_id=None,
                auth_type="none",
                payload=None,
            )
            headers = headers_for_credential(
                credential,
                credential_scope="tenant",
                supports_async=False,
            )
            discovery = await McpService.discover_server(server.id, headers=headers)
            assert discovery.server_name == "mcp-retail-server"
            assert any(tool.remote_tool_name == "return_policy" for tool in discovery.tools)

            stored_server = await McpService.get_server(server.id)
            assert stored_server is not None
            assert stored_server.catalog_digest == discovery.catalog_digest
            assert isinstance(stored_server.last_catalog, dict)

            imported = await McpService.import_tool(
                server_id=server.id,
                remote_tool_name="return_policy",
                created_by_user_id="auth0|live-mcp-smoke",
                credential_scope_policy="tenant_required",
            )
            tool = tool_runtime_from_data(imported)
            events = [
                event
                async for event in tool.run(
                    runtime=build_tool_runtime_context(call_id="live_mcp_return_policy"),
                    input={},
                    call_id="live_mcp_return_policy",
                    stream=True,
                    verbose=True,
                    approval_config_override=None,
                )
            ]

            assert imported.is_active is False
            assert imported.configuration["require_approval"] is True
            assert [event.type for event in events] == [EventType.START, EventType.DELTA, EventType.END]
            final_result = events[-1].content["result"]
            assert "Items can be returned within 30 days in original condition." in json.dumps(final_result)
            assert final_result["content"][0]["type"] == "text"
            _assert_no_sensitive_event_leaks(events)
        finally:
            if server_id is not None:
                await McpService.delete_server(server_id)


@pytest.mark.asyncio
async def test_live_deepwiki_structured_content_is_preserved_through_mcp_tool_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery = await McpService.discover_url(DEEPWIKI_URL)
    read_wiki_structure = next(tool for tool in discovery.tools if tool.remote_tool_name == "read_wiki_structure")
    _imported, events = await _execute_discovered_tool_through_imported_runtime(
        monkeypatch=monkeypatch,
        endpoint_url=DEEPWIKI_URL,
        server_name="deepwiki",
        display_name="DeepWiki",
        discovered_tool=read_wiki_structure,
        tool_name="mcp_deepwiki_read_wiki_structure",
        call_input={"repoName": "modelcontextprotocol/python-sdk"},
        call_id="live_mcp_deepwiki_structure",
    )

    assert [event.type for event in events] == [EventType.START, EventType.DELTA, EventType.END]
    final_result = events[-1].content["result"]
    assert isinstance(final_result.get("structuredContent"), dict)
    assert final_result["structuredContent"]
    _assert_no_sensitive_event_leaks(events)
