"""Official MCP SDK client helpers for the single Streamable HTTP transport."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import (
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    ClientRequest,
    PaginatedRequestParams,
    Tool as McpToolDefinition,
)
from pydantic import BaseModel

from framework.knowledge.sources.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from framework.mcp.credentials import validate_mcp_header_map
from framework.mcp.models import (
    catalog_digest,
    tool_digest,
    validate_json_schema,
    validate_mcp_name_segment,
    validate_streamable_http_endpoint,
)
from framework.security.redaction import redact_text, redact_value


class McpClientError(RuntimeError):
    """Raised when an MCP server call fails.

    ``status_code`` carries the underlying HTTP status when the failure was an
    HTTP error response (extracted from the SDK ExceptionGroup), so callers can
    distinguish 401 (dead credential) from 403 (permission) without string
    matching. It is ``None`` for non-HTTP failures (transport, protocol, etc.).
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class DiscoveredMcpTool:
    remote_tool_name: str
    title: str | None
    description: str | None
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    digest: str

    def catalog_entry(self) -> dict[str, Any]:
        return {
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "remote_tool_name": self.remote_tool_name,
            "title": self.title,
            "tool_digest": self.digest,
        }


@dataclass(frozen=True)
class McpDiscoveryResult:
    server_name: str
    server_version: str | None
    protocol_version: str
    tools: list[DiscoveredMcpTool]
    catalog_digest: str

    def catalog_payload(self) -> dict[str, Any]:
        tools = [tool.catalog_entry() for tool in self.tools]
        return {
            "catalog_digest": self.catalog_digest,
            "protocol_version": self.protocol_version,
            "server_name": self.server_name,
            "server_version": self.server_version,
            "tools": tools,
        }


def _model_to_jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(value, list):
        return [_model_to_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {key: _model_to_jsonable(item) for key, item in value.items()}
    return value


def _headers_for_sdk(headers: dict[str, str] | None) -> dict[str, str] | None:
    if headers is None:
        return None
    return validate_mcp_header_map(headers)


def _exception_detail(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        details: list[str] = []
        for sub_exception in exc.exceptions:
            detail = _exception_detail(sub_exception)
            if detail not in details:
                details.append(detail)
        return "; ".join(details)
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        phrase = response.reason_phrase or "HTTP error"
        if response.status_code in (401, 403):
            return f"HTTP {response.status_code} {phrase}; MCP server rejected the configured credentials"
        return f"HTTP {response.status_code} {phrase}"
    return str(exc) or type(exc).__name__


def _extract_http_status(exc: BaseException) -> int | None:
    """Find the first HTTP status code inside a (possibly grouped) exception."""
    if isinstance(exc, BaseExceptionGroup):
        for sub_exception in exc.exceptions:
            status_code = _extract_http_status(sub_exception)
            if status_code is not None:
                return status_code
        return None
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    return None


def _client_error(message: str, exc: BaseException) -> McpClientError:
    return McpClientError(
        redact_text(f"{message}: {_exception_detail(exc)}"),
        status_code=_extract_http_status(exc),
    )


async def _resolve_public_mcp_endpoint(endpoint_url: str) -> str:
    endpoint = validate_streamable_http_endpoint(endpoint_url)
    try:
        return await assert_url_fetch_allowed(endpoint)
    except UnsafeUrlError as exc:
        raise McpClientError(f"MCP endpoint is not allowed: {exc}") from exc


def _create_mcp_http_client(
    *,
    headers: dict[str, str] | None,
    timeout: httpx.Timeout,
) -> httpx.AsyncClient:
    kwargs: dict[str, Any] = {"follow_redirects": False, "timeout": timeout}
    clean_headers = _headers_for_sdk(headers)
    if clean_headers is not None:
        kwargs["headers"] = clean_headers
    return httpx.AsyncClient(**kwargs)


def _parse_discovered_tool(tool: McpToolDefinition) -> DiscoveredMcpTool:
    remote_tool_name = validate_mcp_name_segment(tool.name, field_name="MCP tool name")
    input_schema = validate_json_schema(
        _model_to_jsonable(tool.inputSchema),
        field_name=f"MCP tool {remote_tool_name!r} inputSchema",
        require_object=True,
    )
    output_schema = _model_to_jsonable(tool.outputSchema)
    if output_schema is not None and not isinstance(output_schema, dict):
        raise McpClientError(f"MCP tool {remote_tool_name!r} returned a non-object outputSchema")
    if output_schema is not None:
        output_schema = validate_json_schema(
            output_schema,
            field_name=f"MCP tool {remote_tool_name!r} outputSchema",
        )
    description = tool.description
    return DiscoveredMcpTool(
        remote_tool_name=remote_tool_name,
        title=tool.title or (tool.annotations.title if tool.annotations else None),
        description=description,
        input_schema=input_schema,
        output_schema=output_schema,
        digest=tool_digest(
            remote_tool_name=remote_tool_name,
            description=description,
            input_schema=input_schema,
            output_schema=output_schema,
        ),
    )


class StreamableHttpMcpClient:
    """Small wrapper around the MCP SDK's Streamable HTTP client."""

    def __init__(self, *, timeout_seconds: float = 30.0, read_timeout_seconds: float = 300.0) -> None:
        self.timeout_seconds = timeout_seconds
        self.read_timeout_seconds = read_timeout_seconds

    async def discover(self, endpoint_url: str, *, headers: dict[str, str] | None = None) -> McpDiscoveryResult:
        endpoint = await _resolve_public_mcp_endpoint(endpoint_url)
        http_client = _create_mcp_http_client(
            headers=headers,
            timeout=httpx.Timeout(self.timeout_seconds, read=self.read_timeout_seconds),
        )
        try:
            async with (
                asyncio.timeout(self.read_timeout_seconds),
                http_client,
                streamable_http_client(
                    endpoint,
                    http_client=http_client,
                ) as (read, write, _get_session_id),
                ClientSession(read, write) as session,
            ):
                initialized = await session.initialize()
                listed = await session.list_tools()
                listed_tools = list(listed.tools)
                seen_cursors: set[str] = set()
                while listed.nextCursor is not None:
                    cursor = listed.nextCursor
                    if cursor in seen_cursors:
                        raise McpClientError("MCP tools/list returned a repeated pagination cursor")
                    seen_cursors.add(cursor)
                    listed = await session.list_tools(params=PaginatedRequestParams(cursor=cursor))
                    listed_tools.extend(listed.tools)
        except Exception as exc:
            raise _client_error(f"MCP discovery failed for {endpoint}", exc) from exc

        tools: list[DiscoveredMcpTool] = []
        errors: list[str] = []
        for tool in listed_tools:
            try:
                tools.append(_parse_discovered_tool(tool))
            except (TypeError, ValueError, McpClientError) as exc:
                errors.append(f"tool {tool.name!r}: {exc}")
        if errors:
            raise McpClientError(redact_text("MCP catalog validation failed: " + "; ".join(errors)))

        tools.sort(key=lambda item: item.remote_tool_name)
        catalog_entries = [tool.catalog_entry() for tool in tools]
        return McpDiscoveryResult(
            server_name=initialized.serverInfo.name,
            server_version=initialized.serverInfo.version,
            protocol_version=initialized.protocolVersion,
            tools=tools,
            catalog_digest=catalog_digest(catalog_entries),
        )

    async def call_tool(
        self,
        endpoint_url: str,
        *,
        remote_tool_name: str,
        arguments: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        endpoint = await _resolve_public_mcp_endpoint(endpoint_url)
        remote_tool_name = validate_mcp_name_segment(remote_tool_name, field_name="remote_tool_name")
        if not isinstance(arguments, dict):
            raise TypeError("MCP tools/call arguments must be an object")
        http_client = _create_mcp_http_client(
            headers=headers,
            timeout=httpx.Timeout(self.timeout_seconds, read=self.read_timeout_seconds),
        )
        try:
            async with (
                http_client,
                streamable_http_client(
                    endpoint,
                    http_client=http_client,
                ) as (read, write, _get_session_id),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                # Runtime validates the captured catalog schema. Low-level dispatch avoids
                # SDK implicit schema discovery and duplicate output validation.
                result = await session.send_request(
                    ClientRequest(
                        CallToolRequest(params=CallToolRequestParams(name=remote_tool_name, arguments=arguments))
                    ),
                    CallToolResult,
                )
        except Exception as exc:
            safe_args = redact_value(arguments)
            raise _client_error(f"MCP tools/call failed for {remote_tool_name!r} with args {safe_args}", exc) from exc

        payload = _model_to_jsonable(result)
        if not isinstance(payload, dict):
            raise McpClientError(f"MCP tools/call for {remote_tool_name!r} returned a non-object result")
        if payload.get("isError") is True:
            safe_payload = redact_value(payload)
            raise McpClientError(redact_text(f"MCP tool {remote_tool_name!r} returned isError=true: {safe_payload}"))
        return payload
