"""Official MCP SDK client helpers for the single Streamable HTTP transport."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal, TypeVar

from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
import httpx2 as httpx
from mcp.client.auth.utils import (
    extract_field_from_www_auth,
    extract_resource_metadata_from_www_auth,
    extract_scope_from_www_auth,
)
from mcp.client.streamable_http import streamable_http_client
from mcp.client.subscriptions import listen
from mcp.shared.dispatcher import ProgressFnT
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import find_invalid_x_mcp_header
from mcp_types import (
    REQUEST_TIMEOUT,
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    ListToolsRequest,
    ListToolsResult,
    PaginatedRequestParams,
    Tool as McpToolDefinition,
    ToolListChangedNotification,
)
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import AnyUrl, BaseModel, ValidationError

from framework.database import connection
from framework.mcp.connection import (
    EvidenceStream,
    HttpEvidence,
    McpConnection,
    McpProtocolError,
    McpSessionInfo,
    TransportFailure,
    negotiate,
)
from framework.mcp.credentials import validate_mcp_header_map
from framework.mcp.session_pool import McpSessionScope, current_session_pool
from framework.mcp_contract import (
    catalog_digest,
    tool_digest,
    validate_json_schema,
    validate_mcp_name_segment,
    validate_streamable_http_endpoint,
)
from framework.security.public_http2 import public_http2_transport
from framework.security.redaction import redact_text, redact_value
from framework.security.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from framework.utils.async_tasks import event_signals
from framework.utils.http_client import create_http2_client

_Result = TypeVar("_Result")


class McpClientError(RuntimeError):
    """Raised when an MCP server call fails.

    ``status_code`` carries the underlying HTTP status when the failure was an
    HTTP error response (extracted from the SDK ExceptionGroup), so callers can
    distinguish 401 (dead credential) from 403 (permission) without string
    matching. It is ``None`` for non-HTTP failures (transport, protocol, etc.).
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        required_scopes: str | None = None,
        resource_metadata_url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.required_scopes = required_scopes
        self.resource_metadata_url = resource_metadata_url


class McpToolResultError(McpClientError):
    """The server completed tools/call and declared an application-level failure."""


class McpRequestTimeoutError(McpClientError):
    """A request timed out; diagnostics deliberately contain no request content."""

    def __init__(self) -> None:
        super().__init__("MCP server request timed out")


_REMOTE_FAILURES = (
    MCPError,
    McpClientError,
    McpProtocolError,
    httpx.HTTPError,
    ValidationError,
    TimeoutError,
    BrokenResourceError,
    ClosedResourceError,
    EndOfStream,
)


def _is_remote_failure(exc: BaseException) -> bool:
    if isinstance(exc, BaseExceptionGroup):
        return all(_is_remote_failure(child) for child in exc.exceptions)
    return isinstance(exc, _REMOTE_FAILURES)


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
    server_name: str | None
    server_version: str | None
    protocol_version: str
    tools: list[DiscoveredMcpTool]
    catalog_digest: str
    cache_ttl_ms: int | None = None
    cache_scope: Literal["private", "public"] | None = None

    def __post_init__(self) -> None:
        if self.cache_ttl_ms is not None and (type(self.cache_ttl_ms) is not int or self.cache_ttl_ms < 0):
            raise McpClientError("MCP cache ttl must be a non-negative integer")
        if self.cache_scope not in (None, "private", "public"):
            raise McpClientError("MCP cache scope must be private or public")
        if (self.cache_ttl_ms is None) != (self.cache_scope is None):
            raise McpClientError("MCP cache hints must provide ttl and scope together")

    def catalog_payload(self) -> dict[str, Any]:
        tools = [tool.catalog_entry() for tool in self.tools]
        return {
            "catalog_digest": self.catalog_digest,
            "protocol_version": self.protocol_version,
            "server_name": self.server_name,
            "server_version": self.server_version,
            "tools": tools,
            **(
                {"cache_ttl_ms": self.cache_ttl_ms, "cache_scope": self.cache_scope}
                if self.cache_ttl_ms is not None
                else {}
            ),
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
    response = _extract_http_response(exc)
    if response is not None:
        phrase = response.reason_phrase or "HTTP error"
        if response.status_code in (401, 403):
            return f"HTTP {response.status_code} {phrase}; MCP server rejected the configured credentials"
        return f"HTTP {response.status_code} {phrase}"
    if isinstance(exc, ValidationError):
        return str(exc.errors(include_input=False, include_url=False))
    return str(exc) or type(exc).__name__


def _extract_http_response(exc: BaseException) -> httpx.Response | None:
    """Find the first HTTP response inside a (possibly grouped) exception."""
    if isinstance(exc, BaseExceptionGroup):
        for sub_exception in exc.exceptions:
            response = _extract_http_response(sub_exception)
            if response is not None:
                return response
        return None
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response
    if isinstance(exc, MCPError) and isinstance(exc.data, TransportFailure):
        return exc.data.response
    return None


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, BaseExceptionGroup):
        return any(_is_timeout(child) for child in exc.exceptions)
    return isinstance(exc, (TimeoutError, httpx.TimeoutException)) or (
        isinstance(exc, MCPError) and exc.code == REQUEST_TIMEOUT
    )


def _client_error(message: str, exc: BaseException) -> McpClientError:
    if isinstance(exc, BaseExceptionGroup) and not _is_remote_failure(exc):
        raise exc
    response = _extract_http_response(exc)
    status_code = response.status_code if response is not None else None
    if status_code is None and _is_timeout(exc):
        return McpRequestTimeoutError()
    return McpClientError(
        redact_text(f"{message}: {_exception_detail(exc)}"),
        status_code=status_code,
        resource_metadata_url=extract_resource_metadata_from_www_auth(response) if response is not None else None,
        required_scopes=(
            extract_scope_from_www_auth(response)
            if response is not None
            and response.status_code == 403
            and extract_field_from_www_auth(response, "error") == "insufficient_scope"
            else None
        ),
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
        "transport": public_http2_transport(),
        "trust_env": False,
    }
    clean_headers = _headers_for_sdk(headers)
    if clean_headers is not None:
        kwargs["headers"] = clean_headers
    return create_http2_client(**kwargs)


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


def _parse_discovered_tool(tool: McpToolDefinition, *, modern: bool = False) -> DiscoveredMcpTool:
    remote_tool_name = validate_mcp_name_segment(tool.name, field_name="MCP tool name")
    input_schema = validate_json_schema(
        _model_to_jsonable(tool.input_schema),
        field_name=f"MCP tool {remote_tool_name!r} inputSchema",
        require_object=True,
    )
    if modern and (reason := find_invalid_x_mcp_header(input_schema)) is not None:
        raise McpClientError(f"MCP tool {remote_tool_name!r} has invalid parameter headers: {reason}")
    output_schema = _model_to_jsonable(tool.output_schema)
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
            title=tool.title or (tool.annotations.title if tool.annotations else None),
            annotations=_model_to_jsonable(tool.annotations) if tool.annotations else None,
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
    ) -> AsyncIterator[tuple[McpConnection, McpSessionInfo]]:
        http_client = _create_mcp_http_client(
            headers=headers,
            timeout=httpx.Timeout(self.timeout_seconds, read=self.read_timeout_seconds),
        )
        evidence = HttpEvidence()
        http_client.event_hooks["response"].append(evidence.observe)
        changed = asyncio.Event()

        async def receive(message: object) -> None:
            if isinstance(message, ToolListChangedNotification):
                changed.set()

        async def invalidate() -> None:
            async for _signal in event_signals(changed):
                if self.session_scope is not None:
                    from framework.mcp.service import (  # noqa: PLC0415  # LAYER-1: cycle via framework.mcp.service
                        McpService,
                    )

                    async with connection.tenant_context(self.session_scope.tenant):
                        await McpService.invalidate_notified_catalog(
                            server_id=self.session_scope.server,
                            credential_id=self.credential_id,
                            endpoint=endpoint,
                        )
                session.catalog_invalidated.set()

        async def subscribe() -> None:
            async with listen(session, tools_list_changed=True) as subscription:
                async for _event in subscription:
                    changed.set()

        async with http_client, streamable_http_client(endpoint, http_client=http_client) as (read, write):
            session = McpConnection(
                EvidenceStream(read, evidence), write, message_handler=receive, timeout=self.read_timeout_seconds
            )
            session.catalog_changed = changed
            session.catalog_invalidated = asyncio.Event()
            async with session, asyncio.TaskGroup() as tasks:
                info = await negotiate(session)
                invalidator = tasks.create_task(invalidate())
                subscriber = (
                    tasks.create_task(subscribe())
                    if info.protocol_version in MODERN_PROTOCOL_VERSIONS
                    and info.capabilities.tools is not None
                    and info.capabilities.tools.list_changed
                    else None
                )
                try:
                    yield session, info
                finally:
                    invalidator.cancel()
                    if subscriber is not None:
                        subscriber.cancel()

    @asynccontextmanager
    async def _session(
        self, endpoint: str, *, headers: dict[str, str] | None
    ) -> AsyncIterator[tuple[McpConnection, McpSessionInfo]]:
        def connect():
            return self._initialized_session(endpoint, headers=headers)

        if self.session_scope is None:
            async with connect() as session:
                yield session
            return
        digest = hashlib.sha256(json.dumps(headers or {}, sort_keys=True).encode()).hexdigest()
        binding = (endpoint, self.credential_id, digest)
        async with current_session_pool().acquire(self.session_scope, binding, connect) as session:
            yield session

    async def _request_session(
        self,
        endpoint: str,
        *,
        headers: dict[str, str] | None,
        request: Callable[[McpConnection, McpSessionInfo], Awaitable[_Result]],
    ) -> _Result:
        for attempt in range(2):
            session: McpConnection | None = None
            try:
                async with self._session(endpoint, headers=headers) as (session, initialized):
                    return await request(session, initialized)
            except MCPError as exc:
                # A matching HTTP POST404 must prove pre-execution rejection for this request.
                # An identical JSON-RPC error over HTTP200 cannot authorize replay of a write.
                confirmed = (
                    session is not None
                    and session.protocol_version not in MODERN_PROTOCOL_VERSIONS
                    and isinstance(exc.data, TransportFailure)
                    and exc.data.expired_legacy_session
                )
                if attempt == 1 or self.session_scope is None or not confirmed:
                    raise
        raise AssertionError("MCP session retry exhausted without a result")

    async def discover(self, endpoint_url: str, *, headers: dict[str, str] | None = None) -> McpDiscoveryResult:
        endpoint = await _resolve_public_mcp_endpoint(endpoint_url)
        try:
            async with (
                asyncio.timeout(self.read_timeout_seconds),
                self._session(endpoint, headers=headers) as (session, initialized),
            ):
                listed = await session.send_request(ListToolsRequest(), ListToolsResult)
                listed_tools = list(listed.tools)
                ttl_hints = [listed.ttl_ms]
                private_cache = listed.cache_scope == "private"
                seen_cursors: set[str] = set()
                while listed.next_cursor is not None:
                    cursor = listed.next_cursor
                    if cursor in seen_cursors:
                        raise McpClientError("MCP tools/list returned a repeated pagination cursor")
                    seen_cursors.add(cursor)
                    listed = await session.send_request(
                        ListToolsRequest(params=PaginatedRequestParams(cursor=cursor)), ListToolsResult
                    )
                    listed_tools.extend(listed.tools)
                    ttl_hints.append(listed.ttl_ms)
                    private_cache = private_cache or listed.cache_scope == "private"
        except (*_REMOTE_FAILURES, ExceptionGroup) as exc:
            raise _client_error(f"MCP discovery failed for {endpoint}", exc) from exc

        tools: list[DiscoveredMcpTool] = []
        errors: list[str] = []
        for tool in listed_tools:
            try:
                tools.append(
                    _parse_discovered_tool(tool, modern=initialized.protocol_version in MODERN_PROTOCOL_VERSIONS)
                )
            except (TypeError, ValueError, McpClientError) as exc:
                errors.append(f"tool {tool.name!r}: {exc}")
        if errors:
            raise McpClientError(redact_text("MCP catalog validation failed: " + "; ".join(errors)))

        tools.sort(key=lambda item: item.remote_tool_name)
        catalog_entries = [tool.catalog_entry() for tool in tools]
        protocol_version = initialized.protocol_version
        if not isinstance(protocol_version, str):
            raise McpClientError("MCP negotiated protocol version must be a string")
        return McpDiscoveryResult(
            server_name=initialized.server_info.name if initialized.server_info is not None else None,
            server_version=initialized.server_info.version if initialized.server_info is not None else None,
            protocol_version=protocol_version,
            tools=tools,
            catalog_digest=catalog_digest(catalog_entries),
            cache_ttl_ms=min(ttl_hints) if protocol_version in MODERN_PROTOCOL_VERSIONS else None,
            cache_scope=("private" if private_cache else "public")
            if protocol_version in MODERN_PROTOCOL_VERSIONS
            else None,
        )

    async def call_tool(
        self,
        endpoint_url: str,
        *,
        remote_tool_name: str,
        arguments: dict[str, Any],
        headers: dict[str, str] | None = None,
        progress_callback: ProgressFnT | None = None,
        approved_input_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        endpoint = await _resolve_public_mcp_endpoint(endpoint_url)
        remote_tool_name = validate_mcp_name_segment(remote_tool_name, field_name="remote_tool_name")
        if not isinstance(arguments, dict):
            raise TypeError("MCP tools/call arguments must be an object")

        async def request(session: McpConnection, _initialized: McpSessionInfo) -> CallToolResult:

            approved = (
                session.approved_tool_headers(approved_input_schema, arguments)
                if approved_input_schema is not None
                else nullcontext()
            )
            with approved:
                return await session.send_request(
                    CallToolRequest(params=CallToolRequestParams(name=remote_tool_name, arguments=arguments)),
                    CallToolResult,
                    progress_callback=progress_callback,
                )

        try:
            result = await self._request_session(endpoint, headers=headers, request=request)
        except (*_REMOTE_FAILURES, ExceptionGroup) as exc:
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

        async def request(session: McpConnection, initialized: McpSessionInfo) -> McpResourcePage:
            if initialized.capabilities.resources is None:
                return McpResourcePage(kind=kind, supported=False, items=[], next_cursor=None)
            if kind == "resources":
                listed = await session.list_resources(
                    params=PaginatedRequestParams(cursor=cursor) if cursor is not None else None
                )
                items = listed.resources
            else:
                listed = await session.list_resource_templates(
                    params=PaginatedRequestParams(cursor=cursor) if cursor is not None else None
                )
                items = listed.resource_templates
            return McpResourcePage(
                kind=kind,
                supported=True,
                items=[_model_to_jsonable(item) for item in items],
                next_cursor=listed.next_cursor,
            )

        try:
            return await self._request_session(endpoint, headers=headers, request=request)
        except (*_REMOTE_FAILURES, ExceptionGroup) as exc:
            raise _client_error(f"MCP {method} failed for {endpoint}", exc) from exc

    async def read_resource(
        self,
        endpoint_url: str,
        *,
        uri: str,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        parsed_uri = validate_mcp_resource_uri(uri)
        endpoint = await _resolve_public_mcp_endpoint(endpoint_url)

        async def request(session: McpConnection, initialized: McpSessionInfo):
            return (
                await session.read_resource(str(parsed_uri)) if initialized.capabilities.resources is not None else None
            )

        try:
            result = await self._request_session(endpoint, headers=headers, request=request)
        except (*_REMOTE_FAILURES, ExceptionGroup) as exc:
            raise _client_error(f"MCP resources/read failed for {uri!r}", exc) from exc
        if result is None:
            raise McpClientError(f"MCP server at {endpoint} does not advertise the resources capability")
        payload = _model_to_jsonable(result)
        if not isinstance(payload, dict) or not isinstance(payload.get("contents"), list):
            raise McpClientError(f"MCP resources/read for {uri!r} returned no contents list")
        return payload
