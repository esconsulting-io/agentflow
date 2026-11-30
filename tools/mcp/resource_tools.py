"""MCP resource access for connected servers the calling agent can already use.

A server is "connected" for this run when at least one of its imported tools is in
the run's resolved tool catalog. That catalog already applies agent assignment,
scoped-runtime enablement, and per-user OAuth visibility, and the chosen tool's
own credential path authenticates the resource request.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from framework.context.tool_context import get_auth_principal, get_tools
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.mcp.client import McpResourceListKind, McpResourcePage
from framework.mcp.runtime_tool import MCP_REQUEST_FAILURES, McpTool, mcp_request_tool_error
from framework.mcp.service import McpService
from framework.services.agent_tool_assignment_service import AgentToolAuthorityError
from framework.services.execution_guard import execution_guard
from framework.services.tool_service import ToolService, tool_runtime_from_data
from framework.tools.catalog import MCP_SERVER_TOOL_SOURCE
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


async def _connected_server_tool(server: str, *, tool_name: str, inputs: dict[str, Any]) -> McpTool:
    """Return the assigned MCP tool whose server and credentials front ``server``."""
    visible_tool_names = get_tools()
    if visible_tool_names is None:
        raise _resource_error(
            "MCP resources require an agent run with a resolved tool catalog.",
            tool_name=tool_name,
            inputs=inputs,
            error_type="MCP_RESOURCE_CONTEXT_REQUIRED",
        )
    tools_by_server: dict[str, list[McpTool]] = {}
    for tool_data in await ToolService.list_tools_by_names(sorted(visible_tool_names)):
        if tool_data.source != MCP_SERVER_TOOL_SOURCE or not tool_data.runtime_available:
            continue
        mcp_tool = tool_runtime_from_data(tool_data)
        if not isinstance(mcp_tool, McpTool):
            raise TypeError(f"MCP catalog tool {tool_data.name!r} did not build an McpTool")
        tools_by_server.setdefault(mcp_tool.mcp_config.server_id, []).append(mcp_tool)
    principal = get_auth_principal()
    connected = {
        record.name: record
        for record in await McpService.list_servers_by_ids(tools_by_server)
        if record.available
        and runtime_resource_is_enabled(
            principal,
            resource_type="mcp_server",
            resource_name=record.id,
            resource_id=record.id,
        )
    }
    record = connected.get(server)
    if record is None:
        available = ", ".join(sorted(connected)) or "none"
        raise _resource_error(
            f"MCP server {server!r} is not connected for this agent. Connected servers: {available}.",
            tool_name=tool_name,
            inputs=inputs,
            error_type="MCP_SERVER_NOT_CONNECTED",
        )
    # OAuth credentials refuse background tools, so a blocking tool fronts the request when one exists.
    return min(tools_by_server[record.id], key=lambda item: (item.supports_async, item.name))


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


def _content_for_model(content: dict[str, Any]) -> dict[str, Any]:
    """Keep text contents; describe binary blobs instead of returning base64 to the model."""
    projected = {key: content[key] for key in ("uri", "mimeType", "text") if key in content}
    if "blob" in content:
        projected["blob_omitted"] = True
        projected["blob_base64_chars"] = len(content["blob"])
    return projected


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
    anchor = await _connected_server_tool(server, tool_name="list_mcp_resources", inputs=inputs)
    try:
        async with execution_guard(
            agent_id=runtime.identity.agent_id,
            tool_names=(anchor.name,) if runtime.identity.agent_id else (),
        ):
            page = await anchor.request_server(
                lambda client, endpoint_url, headers: client.list_resources(
                    endpoint_url,
                    kind=kind,
                    cursor=cursor,
                    headers=headers,
                ),
                runtime=runtime,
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
    return _page_payload(server, page, query=query)


@tool(
    label="Read MCP Resource",
    description=(
        "Read one resource from a connected MCP server by its exact URI, as listed by list_mcp_resources "
        "or expanded from a listed URI template. Binary contents are described, not returned."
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
    anchor = await _connected_server_tool(server, tool_name="read_mcp_resource", inputs=inputs)
    try:
        async with execution_guard(
            agent_id=runtime.identity.agent_id,
            tool_names=(anchor.name,) if runtime.identity.agent_id else (),
        ):
            payload = await anchor.request_server(
                lambda client, endpoint_url, headers: client.read_resource(endpoint_url, uri=uri, headers=headers),
                runtime=runtime,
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
    return {
        "content_trust": UNTRUSTED_EXTERNAL,
        "server": server,
        "uri": uri,
        "contents": [_content_for_model(content) for content in payload["contents"]],
    }
