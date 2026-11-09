#!/usr/bin/env python3
"""Exercise live MCP discovery, import, execution, and event redaction.

Prerequisites:
- DATABASE_URL and a migrated tenant database.
- AGENTFLOW_LIVE_MCP_TENANT (defaults to ``agentflow``).
- Network access to mcpdemo.tools and mcp.deepwiki.com.

The retail probe creates and deletes one disposable MCP server row.
"""

from __future__ import annotations

import asyncio
import json
import os
from unittest.mock import patch
import uuid

from framework.database.connection import tenant_context
from framework.mcp.client import DiscoveredMcpTool
from framework.mcp.credentials import McpCredentialRecord, headers_for_credential
from framework.mcp.models import McpServerRecord
from framework.mcp.service import McpService
from framework.models.executable import Event, EventMetadata, EventType
from framework.services.tool_service import ToolData, ToolService, tool_runtime_from_data
from framework.tools.runtime_context import build_tool_runtime_context

MCP_DEMO_URL = "https://mcpdemo.tools/mcp"
DEEPWIKI_URL = "https://mcp.deepwiki.com/mcp"


def _assert_no_sensitive_event_leaks(events: list[Event]) -> None:
    public_surface = []
    control_surface = []
    for event in events:
        metadata = event.metadata or EventMetadata()
        metadata_surface = {
            "additional_data": metadata.additional_data,
            "content_type": metadata.content_type,
            "description": metadata.description,
            "display_name": metadata.display_name,
        }
        public_surface.append({"content": event.content, "metadata": metadata_surface, "type": event.type.value})
        start_input = (
            event.content.get("input") if event.type == EventType.START and isinstance(event.content, dict) else None
        )
        control_surface.append({"metadata": metadata_surface, "start_input": start_input, "type": event.type.value})

    serialized_public = json.dumps(public_surface, default=str).lower()
    for forbidden_field in (
        '"authorization":',
        '"access_token":',
        '"refresh_token":',
        '"encrypted_payload":',
        '"ciphertext":',
    ):
        assert forbidden_field not in serialized_public

    serialized_control = json.dumps(control_surface, default=str).lower()
    for forbidden in ("authorization", "bearer ", "access_token", "refresh_token", "encrypted_payload", "ciphertext"):
        assert forbidden not in serialized_control


async def _execute_discovered_tool(
    *,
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

    async def save_tool(tool_data: ToolData, *, session=None) -> bool:  # noqa: ANN001
        assert session is None
        saved_tools.append(tool_data)
        return True

    async def get_server(server_id: str, *, session=None):  # noqa: ANN001
        assert server_id == server.id
        assert session is None
        return server

    async def get_runtime_credential(
        *,
        server_id: str,
        credential_scope: str,
        user_id: str | None,
        session=None,  # noqa: ANN001
    ):
        assert (server_id, credential_scope, user_id) == (server.id, "tenant", None)
        assert session is None
        return McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=server.id,
            credential_scope="tenant",
            user_id=None,
            auth_type="none",
            encrypted_payload=None,
            status="active",
        )

    with (
        patch.object(ToolService, "_save_tool", save_tool),
        patch.object(McpService, "get_server", get_server),
        patch.object(McpService, "get_runtime_credential", get_runtime_credential),
    ):
        imported = await ToolService.create_mcp_tool(
            user_id="auth0|manual-mcp-admin",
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
                runtime=build_tool_runtime_context(call_id=call_id),
                input=call_input,
                call_id=call_id,
                stream=True,
                verbose=True,
                approval_config_override=None,
            )
        ]
    return imported, events


async def _probe_retail_server() -> None:
    tenant_name = os.getenv("AGENTFLOW_LIVE_MCP_TENANT", "agentflow")
    server_id: str | None = None
    async with tenant_context(tenant_name):
        server = await McpService.create_server(
            name=f"retail_demo_{uuid.uuid4().hex[:8]}",
            display_name="Retail Demo Manual Smoke",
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
            discovery = await McpService.discover_server(
                server.id,
                headers=headers_for_credential(credential, credential_scope="tenant", supports_async=False),
            )
            assert any(tool.remote_tool_name == "return_policy" for tool in discovery.tools)
            imported = await McpService.import_tool(
                server_id=server.id,
                remote_tool_name="return_policy",
                created_by_user_id="auth0|manual-mcp-admin",
                credential_scope_policy="tenant_required",
            )
            events = [
                event
                async for event in tool_runtime_from_data(imported).run(
                    runtime=build_tool_runtime_context(call_id="manual_mcp_return_policy"),
                    input={},
                    call_id="manual_mcp_return_policy",
                    stream=True,
                    verbose=True,
                    approval_config_override=None,
                )
            ]
            assert imported.available is False
            assert imported.configuration["require_approval"] is True
            assert [event.type for event in events] == [EventType.START, EventType.DELTA, EventType.END]
            assert events[-1].content["result"]["content"][0]["type"] == "text"
            _assert_no_sensitive_event_leaks(events)
            print("PASS mcpdemo.tools: discovery, persisted import, runtime execution, and redaction")
        finally:
            if server_id is not None:
                await McpService.delete_server(server_id)


async def _probe_deepwiki() -> None:
    discovery = await McpService.discover_url(DEEPWIKI_URL)
    discovered = next(tool for tool in discovery.tools if tool.remote_tool_name == "read_wiki_structure")
    _, events = await _execute_discovered_tool(
        endpoint_url=DEEPWIKI_URL,
        server_name="deepwiki",
        display_name="DeepWiki",
        discovered_tool=discovered,
        tool_name="mcp_deepwiki_read_wiki_structure",
        call_input={"repoName": "modelcontextprotocol/python-sdk"},
        call_id="manual_mcp_deepwiki_structure",
    )
    assert [event.type for event in events] == [EventType.START, EventType.DELTA, EventType.END]
    assert events[-1].content["result"].get("structuredContent")
    _assert_no_sensitive_event_leaks(events)
    print("PASS mcp.deepwiki.com: structured content and event redaction")


async def main() -> None:
    if not os.getenv("DATABASE_URL"):
        raise RuntimeError("DATABASE_URL is required for the persisted retail MCP probe")
    await _probe_retail_server()
    await _probe_deepwiki()


if __name__ == "__main__":
    asyncio.run(main())
