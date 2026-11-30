"""Official MCP SDK client helpers for the single Streamable HTTP transport."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.session import ProgressFnT
from mcp.types import (
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    ClientRequest,
    InitializeResult,
    PaginatedRequestParams,
    ServerNotification,
    Tool as McpToolDefinition,
    ToolListChangedNotification,
)
from pydantic import AnyUrl, BaseModel, ValidationError

from framework.mcp.credentials import validate_mcp_header_map
from framework.mcp.models import (
    catalog_digest,
    tool_digest,
    validate_json_schema,
    validate_mcp_name_segment,
    validate_streamable_http_endpoint,
)
from framework.mcp.session_pool import McpSessionScope, current_session_pool
from framework.security.public_http import public_http_transport
from framework.security.redaction import redact_text, redact_value
from framework.security.url_safety import UnsafeUrlError, assert_url_fetch_allowed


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


class McpToolResultError(McpClientError):
    """The server completed tools/call and declared an application-level failure."""


class McpRequestTimeoutError(McpClientError):
    """A request timed out; diagnostics deliberately contain no request content."""

    def __init__(self) -> None:
        super().__init__("MCP server request timed out")


class _CatalogSession(ClientSession):
    catalog_changed: asyncio.Event
    catalog_invalidated: asyncio.Event


@dataclass(frozen=True)
class DiscoveredMcpTool:
    remote_tool_name: str
    title: str | None
    description: str | None
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    digest: str
    annotations: dict[str, Any] | None = None

    def catalog_entry(self) -> dict[str, Any]:
        return {
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "remote_tool_name": self.remote_tool_name,
            "title": self.title,
            "tool_digest": self.digest,
            "annotations": self.annotations,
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


McpResourceListKind = Literal["resources", "templates"]


@dataclass(frozen=True)
class McpResourcePage:
    """One ``resources/list`` or ``resources/templates/list`` page.

    ``supported`` is false when the server's initialize result does not
    advertise the ``resources`` capability; no list request is sent then.
    """

    kind: McpResourceListKind
    supported: bool
    items: list[dict[str, Any]]
    next_cursor: str | None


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


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, BaseExceptionGroup):
        return any(_is_timeout(child) for child in exc.exceptions)
    return isinstance(exc, (TimeoutError, httpx.TimeoutException))


def _client_error(message: str, exc: BaseException) -> McpClientError:
    status_code = _extract_http_status(exc)
    if status_code is None and _is_timeout(exc):
        return McpRequestTimeoutError()
    return McpClientError(
        redact_text(f"{message}: {_exception_detail(exc)}"),
        status_code=status_code,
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
    kwargs: dict[str, Any] = {
        "follow_redirects": False,
        "timeout": timeout,
        "transport": public_http_transport(),
        "trust_env": False,
    }
    clean_headers = _headers_for_sdk(headers)
    if clean_headers is not None:
        kwargs["headers"] = clean_headers
    return httpx.AsyncClient(**kwargs)


def validate_mcp_resource_uri(uri: str) -> AnyUrl:
    """Accept only a URI that the SDK sends byte-for-byte as given.

    The SDK serializes ``AnyUrl`` canonically (lowercased scheme/host, trailing
    root slash, percent-encoding). Listed URIs are already in that form, so a
    mismatch means the caller rewrote or invented the URI.
    """
    if not isinstance(uri, str) or not uri:
        raise ValueError("MCP resource uri must be a non-empty string")
    try:
        parsed = AnyUrl(uri)
    except ValidationError as exc:
        raise ValueError(f"MCP resource uri {uri!r} is not a valid URI") from exc
    if str(parsed) != uri:
        raise ValueError(f"MCP resource uri {uri!r} is not canonical; pass the exact uri the server listed")
    return parsed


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
        annotations=_model_to_jsonable(tool.annotations) if tool.annotations else None,
        digest=tool_digest(
            remote_tool_name=remote_tool_name,
            description=description,
            input_schema=input_schema,
            output_schema=output_schema,
        ),
    )


class StreamableHttpMcpClient:
    """Small wrapper around the MCP SDK's Streamable HTTP client."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 30.0,
        read_timeout_seconds: float = 300.0,
        session_scope: McpSessionScope | None = None,
        credential_id: str = "",
    ) -> None:
        self.session_scope = session_scope
        self.credential_id = credential_id
        self.timeout_seconds = timeout_seconds
        self.read_timeout_seconds = read_timeout_seconds

    @asynccontextmanager
    async def _initialized_session(
        self,
        endpoint: str,
        *,
        headers: dict[str, str] | None,
    ) -> AsyncIterator[tuple[ClientSession, InitializeResult]]:
        http_client = _create_mcp_http_client(
            headers=headers,
            timeout=httpx.Timeout(self.timeout_seconds, read=self.read_timeout_seconds),
        )
        changed = asyncio.Event()

        async def receive(message: object) -> None:
            if isinstance(message, ServerNotification) and isinstance(message.root, ToolListChangedNotification):
                changed.set()

        async def invalidate() -> None:
            await changed.wait()
            if self.session_scope is not None:
                from framework.database.connection import tenant_context
                from framework.mcp.service import McpService

                async with tenant_context(self.session_scope.tenant):
                    await McpService.invalidate_notified_catalog(
                        server_id=self.session_scope.server,
                        credential_id=self.credential_id,
                        endpoint=endpoint,
                    )

            session.catalog_invalidated.set()

        async with (
            http_client,
            streamable_http_client(
                endpoint,
                http_client=http_client,
            ) as (read, write, _get_session_id),
        ):
            session = _CatalogSession(read, write, message_handler=receive)
            session.catalog_changed = changed
            session.catalog_invalidated = asyncio.Event()
            async with session, asyncio.TaskGroup() as tasks:
                invalidator = tasks.create_task(invalidate())
                try:
                    yield session, await session.initialize()
                finally:
                    if changed.is_set():
                        await invalidator
                    else:
                        invalidator.cancel()

    @asynccontextmanager
    async def _session(
        self, endpoint: str, *, headers: dict[str, str] | None
    ) -> AsyncIterator[tuple[ClientSession, InitializeResult]]:
        def connect():
            return self._initialized_session(endpoint, headers=headers)

        if self.session_scope is None:
            async with connect() as session:
                yield session
            return
        digest = hashlib.sha256(json.dumps(headers or {}, sort_keys=True).encode()).hexdigest()
        binding = (endpoint, self.credential_id, digest)
        async with current_session_pool().acquire(self.session_scope, binding, connect) as session:
            if isinstance(session[0], _CatalogSession) and session[0].catalog_changed.is_set():
                await session[0].catalog_invalidated.wait()
                raise McpClientError("MCP tool catalog changed; rediscover the server before calling its tools")
            yield session

    async def discover(self, endpoint_url: str, *, headers: dict[str, str] | None = None) -> McpDiscoveryResult:
        endpoint = await _resolve_public_mcp_endpoint(endpoint_url)
        try:
            async with (
                asyncio.timeout(self.read_timeout_seconds),
                self._session(endpoint, headers=headers) as (session, initialized),
            ):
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
        progress_callback: ProgressFnT | None = None,
    ) -> dict[str, Any]:
        endpoint = await _resolve_public_mcp_endpoint(endpoint_url)
        remote_tool_name = validate_mcp_name_segment(remote_tool_name, field_name="remote_tool_name")
        if not isinstance(arguments, dict):
            raise TypeError("MCP tools/call arguments must be an object")
        try:
            async with self._session(endpoint, headers=headers) as (session, _initialized):
                # Runtime validates the captured catalog schema. Low-level dispatch avoids
                # SDK implicit schema discovery and duplicate output validation.
                result = await session.send_request(
                    ClientRequest(
                        CallToolRequest(params=CallToolRequestParams(name=remote_tool_name, arguments=arguments))
                    ),
                    CallToolResult,
                    progress_callback=progress_callback,
                )
        except Exception as exc:
            safe_args = redact_value(arguments)
            raise _client_error(f"MCP tools/call failed for {remote_tool_name!r} with args {safe_args}", exc) from exc

        payload = _model_to_jsonable(result)
        if not isinstance(payload, dict):
            raise McpClientError(f"MCP tools/call for {remote_tool_name!r} returned a non-object result")
        if payload.get("isError") is True:
            text = "\n".join(item["text"] for item in payload.get("content", []) if item.get("type") == "text")
            raise McpToolResultError(redact_text(text) if text else "MCP server reported a tool failure")
        return payload

    async def list_resources(
        self,
        endpoint_url: str,
        *,
        kind: McpResourceListKind,
        cursor: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> McpResourcePage:
        if kind not in ("resources", "templates"):
            raise ValueError("MCP resource list kind must be 'resources' or 'templates'")
        if cursor is not None and (not isinstance(cursor, str) or not cursor):
            raise ValueError("MCP resource list cursor must be a non-empty string when provided")
        endpoint = await _resolve_public_mcp_endpoint(endpoint_url)
        method = "resources/list" if kind == "resources" else "resources/templates/list"
        try:
            async with self._session(endpoint, headers=headers) as (session, initialized):
                if initialized.capabilities.resources is None:
                    return McpResourcePage(kind=kind, supported=False, items=[], next_cursor=None)
                if kind == "resources":
                    listed = await session.list_resources(cursor)
                    items = listed.resources
                else:
                    listed = await session.list_resource_templates(cursor)
                    items = listed.resourceTemplates
        except Exception as exc:
            raise _client_error(f"MCP {method} failed for {endpoint}", exc) from exc
        return McpResourcePage(
            kind=kind,
            supported=True,
            items=[_model_to_jsonable(item) for item in items],
            next_cursor=listed.nextCursor,
        )

    async def read_resource(
        self,
        endpoint_url: str,
        *,
        uri: str,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        parsed_uri = validate_mcp_resource_uri(uri)
        endpoint = await _resolve_public_mcp_endpoint(endpoint_url)
        try:
            async with self._session(endpoint, headers=headers) as (session, initialized):
                supported = initialized.capabilities.resources is not None
                result = await session.read_resource(parsed_uri) if supported else None
        except Exception as exc:
            raise _client_error(f"MCP resources/read failed for {uri!r}", exc) from exc
        if result is None:
            raise McpClientError(f"MCP server at {endpoint} does not advertise the resources capability")
        payload = _model_to_jsonable(result)
        if not isinstance(payload, dict) or not isinstance(payload.get("contents"), list):
            raise McpClientError(f"MCP resources/read for {uri!r} returned no contents list")
        return payload
