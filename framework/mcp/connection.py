"""SDK2 connection lifetime, explicit negotiation and request-scoped transport evidence."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, cast

from anyio import EndOfStream
import httpx2
from mcp import ClientSession
from mcp.shared.dispatcher import CallOptions
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import find_invalid_x_mcp_header, mcp_param_headers, x_mcp_header_map
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp.shared.message import SessionMessage
import mcp_types as types
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, LATEST_MODERN_VERSION, MODERN_PROTOCOL_VERSIONS


class McpProtocolError(Exception):
    """An external MCP message violates the supported wire or capability contract."""


@dataclass(frozen=True)
class TransportFailure:
    response: httpx2.Response
    server_data: Any = None

    @property
    def expired_legacy_session(self) -> bool:
        request = self.response.request
        return self.response.status_code == 404 and request.method == "POST" and "mcp-session-id" in request.headers


class HttpEvidence:
    def __init__(self) -> None:
        self.rejected: dict[types.RequestId, httpx2.Response] = {}

    async def observe(self, response: httpx2.Response) -> None:
        request = response.request
        if request.method == "POST" and response.status_code >= 300:
            import json

            request_id = json.loads(request.content).get("id")
            if type(request_id) in (str, int):
                self.rejected[request_id] = response
        if 300 <= response.status_code < 400:
            # SDK2 follows eligible same-origin redirects itself. Reject before it can do so.
            raise httpx2.HTTPStatusError("MCP redirects are not allowed", request=request, response=response)


class EvidenceStream:
    """Preserve SDK context propagation while attributing faults to their actual HTTP request."""

    def __init__(self, stream: Any, evidence: HttpEvidence) -> None:
        self.stream = stream
        self.evidence = evidence
        self.last_context = None

    async def receive(self):
        item = await self.stream.receive()
        self.last_context = getattr(self.stream, "last_context", None)
        if isinstance(item, SessionMessage) and isinstance(item.message, types.JSONRPCError):
            response = self.evidence.rejected.pop(item.message.id, None) if item.message.id is not None else None
            if response is not None:
                error = item.message.error.model_copy(
                    update={"data": TransportFailure(response, item.message.error.data)}
                )
                item = SessionMessage(item.message.model_copy(update={"error": error}), item.metadata)
        return item

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self.receive()
        except EndOfStream:
            raise StopAsyncIteration from None

    async def aclose(self) -> None:
        await self.stream.aclose()

    async def __aenter__(self):
        await self.stream.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return await self.stream.__aexit__(exc_type, exc_value, traceback)


class ApprovedHeaderDispatcher(JSONRPCDispatcher):
    """Only explicit approved schemas can contribute parameter-derived HTTP headers."""

    def __init__(self, read_stream, write_stream):
        super().__init__(read_stream, write_stream)
        self.approved_headers: ContextVar[dict[str, str] | None] = ContextVar(
            "mcp_approved_param_headers", default=None
        )

    async def send_raw_request(
        self, method: str, params: Mapping[str, Any] | None = None, opts: CallOptions | None = None
    ):
        headers = self.approved_headers.get()
        if method == "tools/call" and headers is not None:
            opts = cast(CallOptions, dict(opts)) if opts is not None else CallOptions()
            opts["headers"] = {**opts.get("headers", {}), **headers}
        result = await super().send_raw_request(method, params, opts)
        if method == "initialize" and result.get("protocolVersion") not in HANDSHAKE_PROTOCOL_VERSIONS:
            raise McpProtocolError("MCP server returned an unsupported legacy protocolVersion")
        if method == "tools/list":
            tools = result.get("tools")
            if isinstance(tools, list):
                for tool in tools:
                    annotations = tool.get("annotations") if isinstance(tool, dict) else None
                    if not isinstance(annotations, dict):
                        continue  # The SDK validates outer DTO shapes; inspect only values it would coerce.
                    for canonical, alias in (
                        ("readOnlyHint", "read_only_hint"),
                        ("destructiveHint", "destructive_hint"),
                        ("idempotentHint", "idempotent_hint"),
                        ("openWorldHint", "open_world_hint"),
                    ):
                        if alias in annotations:
                            raise McpProtocolError(f"MCP tool annotations require canonical {canonical}")
                        if canonical in annotations and type(annotations[canonical]) is not bool:
                            raise McpProtocolError(f"MCP tool annotation {canonical} must be a boolean when present")
        if result.get("resultType") == "input_required":
            raise McpProtocolError("MCP multi-round-trip input requests are not supported")
        if (
            opts is not None
            and opts.get("headers", {}).get("mcp-protocol-version") in MODERN_PROTOCOL_VERSIONS
            and method
            in {"server/discover", "tools/list", "resources/list", "resources/templates/list", "resources/read"}
        ):
            ttl = result.get("ttlMs")
            if type(ttl) is not int or ttl < 0 or result.get("cacheScope") not in {"private", "public"}:
                raise McpProtocolError(
                    "MCP cache hints require non-negative integer ttlMs and private/public cacheScope"
                )
        return result


class McpConnection(ClientSession):
    catalog_changed: asyncio.Event
    catalog_invalidated: asyncio.Event

    def __init__(self, read_stream, write_stream, *, message_handler, timeout: float):
        self.dispatcher = ApprovedHeaderDispatcher(read_stream, write_stream)
        super().__init__(dispatcher=self.dispatcher, message_handler=message_handler, read_timeout_seconds=timeout)

    @contextmanager
    def approved_tool_headers(self, schema: dict[str, Any], arguments: dict[str, Any]):
        if self.protocol_version in MODERN_PROTOCOL_VERSIONS:
            reason = find_invalid_x_mcp_header(schema)
            if reason is not None:
                raise McpProtocolError(f"Approved MCP input schema has invalid parameter headers: {reason}")
            headers = mcp_param_headers(x_mcp_header_map(schema), arguments)
        else:
            headers = {}
        token = self.dispatcher.approved_headers.set(headers)
        try:
            yield
        finally:
            self.dispatcher.approved_headers.reset(token)


@dataclass(frozen=True)
class McpSessionInfo:
    protocol_version: str
    server_info: types.Implementation | None
    capabilities: types.ServerCapabilities


async def negotiate(session: McpConnection) -> McpSessionInfo:
    """Probe read-only discovery; never downgrade authentication or ambiguous transport failures."""
    try:
        raw = await session.send_discover(LATEST_MODERN_VERSION)
    except MCPError as exc:
        failure = exc.data if isinstance(exc.data, TransportFailure) else None
        data = failure.server_data if failure is not None else exc.data
        unsupported_legacy = (
            exc.code == types.UNSUPPORTED_PROTOCOL_VERSION
            and isinstance(data, dict)
            and isinstance(data.get("supported"), list)
            and not set(data["supported"]).intersection(MODERN_PROTOCOL_VERSIONS)
        )
        legacy = exc.code in (types.METHOD_NOT_FOUND, types.INVALID_REQUEST) or unsupported_legacy
        if failure is not None and failure.response.status_code not in (400, 404, 405):
            legacy = False
        if not legacy:
            raise
        await session.initialize()
    else:
        discovered = types.DiscoverResult.model_validate(raw)
        if not any(version in MODERN_PROTOCOL_VERSIONS for version in discovered.supported_versions):
            raise McpProtocolError("MCP server has no mutually supported modern protocol version")
        session.adopt(discovered)
    version = session.protocol_version
    server_info = session.server_info
    capabilities = session.server_capabilities
    if version is None or capabilities is None:
        raise RuntimeError("MCP negotiation did not install protocol version and capabilities")
    return McpSessionInfo(version, server_info, capabilities)
