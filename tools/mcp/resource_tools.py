"""MCP resource access through an assigned server and the calling user's credentials."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from framework.context.tool_context import get_auth_principal
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.mcp.client import McpResourceListKind, McpResourcePage, validate_mcp_resource_uri
from framework.mcp.runtime_cache import mcp_runtime_cache_key
from framework.mcp.runtime_tool import (
    MCP_REQUEST_FAILURES,
    mark_mcp_request_success,
    mcp_request_tool_error,
    request_mcp_server,
)
from framework.mcp.server_assignment import load_assigned_mcp_server
from framework.services.agent_tool_assignment_service import AgentToolAuthorityError
from framework.services.execution_guard import execution_guard
from framework.tools.content_trust import UNTRUSTED_EXTERNAL
from framework.tools.runtime_context import ToolRuntimeContext

MAX_SERVER_NAME_CHARS = 128
MAX_RESOURCE_URI_CHARS = 2048
MAX_CURSOR_CHARS = 2048
MAX_QUERY_CHARS = 200

McpServerName = Annotated[str, Field(min_length=1, max_length=MAX_SERVER_NAME_CHARS)]
McpResourceUri = Annotated[str, Field(min_length=1, max_length=MAX_RESOURCE_URI_CHARS)]
McpResourceCursor = Annotated[str, Field(min_length=1, max_length=MAX_CURSOR_CHARS)]
McpResourceQuery = Annotated[str, Field(min_length=1, max_length=MAX_QUERY_CHARS)]


def _resource_error(message: str, *, tool_name: str, inputs: dict[str, Any], error_type: str) -> ToolError:
    return ToolError(
        message=message,
        tool_name=tool_name,
        error_type=error_type,
        is_retryable=False,
        inputs=inputs,
    )


async def _connected_server(server_name: str, *, tool_name: str, inputs: dict[str, Any], runtime: ToolRuntimeContext):
    agent_id = runtime.identity.agent_id
    if agent_id is None:
        raise _resource_error(
            "MCP resources require an agent execution context",
            tool_name=tool_name,
            inputs=inputs,
            error_type="MCP_SERVER_NOT_CONNECTED",
        )

    async def load():
        server = await load_assigned_mcp_server(agent_id, server_name=server_name)
        if server is None:
            raise _resource_error(
                f"MCP server '{server_name}' is not assigned or is unavailable for this agent.",
                tool_name=tool_name,
                inputs=inputs,
                error_type="MCP_SERVER_NOT_CONNECTED",
            )
        return server

    cache = runtime.mcp_runtime_cache
    server = await cache.resolve(cache.servers, mcp_runtime_cache_key(runtime, f"name:{server_name}"), load)
    if not runtime_resource_is_enabled(
        get_auth_principal(), resource_type="mcp_server", resource_name=server.id, resource_id=server.id
    ):
        raise _resource_error(
            f"MCP server '{server_name}' is not assigned or is unavailable for this agent.",
            tool_name=tool_name,
            inputs=inputs,
            error_type="MCP_SERVER_NOT_CONNECTED",
        )
    return server


# Icons (often inline data: images), annotations, and _meta are client UI hints, not model context.
MODEL_LISTING_FIELDS = ("uri", "uriTemplate", "name", "title", "description", "mimeType", "size")
QUERY_MATCH_FIELDS = ("uri", "uriTemplate", "name", "title", "description")


def _page_payload(server: str, page: McpResourcePage, *, query: str | None) -> dict[str, Any]:
    items = [{key: item[key] for key in MODEL_LISTING_FIELDS if key in item} for item in page.items]
    if query is not None:
        needle = query.casefold()
        items = [
            item
            for item in items
            if any(needle in str(item[key]).casefold() for key in QUERY_MATCH_FIELDS if key in item)
        ]
    return {
        "content_trust": UNTRUSTED_EXTERNAL,
        "server": server,
        "kind": page.kind,
        "resources_supported": page.supported,
        "query": query,
        "page_item_count": len(page.items),
        "items": items,
        "next_cursor": page.next_cursor,
    }


@tool(
    label="List MCP Resources",
    description=(
        "List resources or resource templates published by a connected MCP server. "
        "Pass server as the MCP server name. Use kind='templates' for parameterized URI templates. "
        "Pass query to keep only entries whose uri, name, title, or description contains it (case-insensitive); "
        "large servers publish hundreds of resources, so filter by topic first. "
        "next_cursor is opaque: pass it back unchanged as cursor to fetch the next page, and never invent one."
    ),
    tags=["mcp", "resources"],
    group="MCP",
    icon="plug-2",
    timeline_source="mcp",
    supports_async=False,
    timeout=60.0,
    evictable=True,
    cache="never",
)
async def list_mcp_resources(
    server: McpServerName,
    kind: McpResourceListKind = "resources",
    cursor: McpResourceCursor | None = None,
    query: McpResourceQuery | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """List resources or resource templates from a connected MCP server.

    Args:
        server: Name of a connected MCP server.
        kind: "resources" for concrete resources or "templates" for URI templates.
        cursor: next_cursor from a previous page of the same server and kind.
        query: Case-insensitive text that each returned entry's uri, name, title, or description contains.
    """
    inputs = {"server": server, "kind": kind, "cursor": cursor, "query": query}
    try:
        async with execution_guard(
            agent_id=runtime.identity.agent_id,
            tool_names=("list_mcp_resources",),
            mcp_runtime=runtime,
        ):
            connected = await _connected_server(server, tool_name="list_mcp_resources", inputs=inputs, runtime=runtime)

            page = await request_mcp_server(
                lambda client, server, headers: client.list_resources(
                    server.endpoint_url,
                    kind=kind,
                    cursor=cursor,
                    headers=headers,
                ),
                server=connected,
                runtime=runtime,
                execution_timeout=60.0,
            )
    except AgentToolAuthorityError as exc:
        raise _resource_error(
            f"MCP server {server!r} is no longer connected for this agent.",
            tool_name="list_mcp_resources",
            inputs=inputs,
            error_type="MCP_SERVER_NOT_CONNECTED",
        ) from exc
    except MCP_REQUEST_FAILURES as exc:
        raise mcp_request_tool_error(
            exc,
            tool_name="list_mcp_resources",
            inputs=inputs,
            call_id=runtime.execution.call_id,
        ) from exc
    result = _page_payload(server, page, query=query)
    await mark_mcp_request_success(server=connected, runtime=runtime)
    return result


@tool(
    label="Read MCP Resource",
    description=(
        "Read one resource from a connected MCP server by its exact URI, as listed by list_mcp_resources "
        "or expanded from a listed URI template. Binary contents remain retrievable; "
        "image resources can be viewed by vision models."
    ),
    tags=["mcp", "resources"],
    group="MCP",
    icon="plug-2",
    timeline_source="mcp",
    supports_async=False,
    timeout=60.0,
    evictable=True,
    cache="never",
)
async def read_mcp_resource(
    server: McpServerName,
    uri: McpResourceUri,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Read a resource from a connected MCP server.

    Args:
        server: Name of a connected MCP server.
        uri: Exact resource URI.
    """
    inputs = {"server": server, "uri": uri}
    try:
        validate_mcp_resource_uri(uri)
    except ValueError as exc:
        raise _resource_error(
            str(exc), tool_name="read_mcp_resource", inputs=inputs, error_type="MCP_RESOURCE_URI_INVALID"
        ) from exc
    try:
        async with execution_guard(
            agent_id=runtime.identity.agent_id,
            tool_names=("read_mcp_resource",),
            mcp_runtime=runtime,
        ):
            connected = await _connected_server(server, tool_name="read_mcp_resource", inputs=inputs, runtime=runtime)

            payload = await request_mcp_server(
                lambda client, server, headers: client.read_resource(server.endpoint_url, uri=uri, headers=headers),
                server=connected,
                runtime=runtime,
                execution_timeout=60.0,
            )
    except AgentToolAuthorityError as exc:
        raise _resource_error(
            f"MCP server {server!r} is no longer connected for this agent.",
            tool_name="read_mcp_resource",
            inputs=inputs,
            error_type="MCP_SERVER_NOT_CONNECTED",
        ) from exc
    except MCP_REQUEST_FAILURES as exc:
        raise mcp_request_tool_error(
            exc,
            tool_name="read_mcp_resource",
            inputs=inputs,
            call_id=runtime.execution.call_id,
        ) from exc
    result = {
        "content_trust": UNTRUSTED_EXTERNAL,
        "server": server,
        "uri": uri,
        "contents": payload["contents"],
    }
    await mark_mcp_request_success(server=connected, runtime=runtime)
    return result
