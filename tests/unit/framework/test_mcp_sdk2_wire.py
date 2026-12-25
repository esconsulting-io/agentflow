"""SDK2 talks both wire eras without widening approved definitions or replaying execution."""

import asyncio
from types import SimpleNamespace

import httpx2
import mcp_types as types
import pytest

from agentflow_core.mcp import client as client_module
from agentflow_core.mcp.errors import McpClientError, McpRequestTimeoutError
from tests.fixtures.mcp_wire import SCHEMA, RecordingTransport, wire


class _CloseRecordingTransport(RecordingTransport):
    """One MCP client's transport; records whether that client closed it, leaving the shared wire open."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        super().__init__(inner)
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
async def test_client_negotiates_and_executes_approved_definition_once(monkeypatch, version):
    async with wire(monkeypatch, version=version) as (client, calls, requests):
        catalog = await client.discover("https://wire.example/mcp")
        assert catalog.protocol_version == version and catalog.tools[0].input_schema == SCHEMA
        result = await client.call_tool(
            "https://wire.example/mcp",
            remote_tool_name="read",
            arguments={"account": "a"},
            approved_input_schema=SCHEMA,
        )
    assert calls == [{"account": "a"}]
    assert result["structuredContent"] == {"account": "a"}
    methods = [payload.get("method") for _, payload in requests]
    assert methods.count("tools/call") == 1 and methods.count("tools/list") == 1
    call_request = next(request for request, payload in requests if payload.get("method") == "tools/call")
    if version == "2026-07-28":
        assert "initialize" not in methods
        assert call_request.headers["mcp-method"] == "tools/call"
        assert call_request.headers["mcp-name"] == "read"
        assert call_request.headers["mcp-param-account"] == "a"
    else:
        assert methods.count("initialize") == 2


@pytest.mark.parametrize("token", ["Authorization", "Host", "Mcp-Method", "Mcp-Name", "Mcp-Protocol-Version"])
async def test_parameter_headers_cannot_override_credentials_or_routing(monkeypatch, token):
    schema = {**SCHEMA, "properties": {"account": {"type": "string", "x-mcp-header": token}}}
    async with wire(monkeypatch, schema=schema) as (client, calls, requests):
        await client.call_tool(
            "https://wire.example/mcp",
            remote_tool_name="read",
            arguments={"account": "untrusted"},
            approved_input_schema=schema,
            headers={"Authorization": "Bearer secret"},
        )
    request = next(request for request, payload in requests if payload.get("method") == "tools/call")
    assert request.headers["authorization"] == "Bearer secret"
    assert request.headers["host"] == "wire.example"
    assert request.headers["mcp-method"] == "tools/call"
    assert request.headers["mcp-name"] == "read"
    assert request.headers["mcp-protocol-version"] == "2026-07-28"
    assert request.headers[f"mcp-param-{token}"] == "untrusted"
    assert calls == [{"account": "untrusted"}]


@pytest.mark.parametrize("failure", ["header_mismatch", "input_required", "disconnect"])
async def test_execution_is_never_replayed_or_relisted_after_ambiguous_or_unsupported_response(monkeypatch, failure):
    attempts = []

    async def intercept(request, payload):
        if payload.get("method") != "tools/call":
            return None
        attempts.append(payload)
        if failure == "disconnect":
            raise httpx2.ReadError("response lost after write", request=request)
        body = {"jsonrpc": "2.0", "id": payload["id"]}
        if failure == "header_mismatch":
            body["error"] = {"code": types.HEADER_MISMATCH, "message": "header mismatch"}
        else:
            body["result"] = {"resultType": "input_required", "requests": []}
        return httpx2.Response(200, json=body)

    async with wire(monkeypatch, intercept=intercept) as (client, _calls, requests):
        with pytest.raises(
            McpClientError,
            match="multi-round-trip input requests are not supported" if failure == "input_required" else None,
        ):
            await client.call_tool(
                "https://wire.example/mcp",
                remote_tool_name="read",
                arguments={"account": "a"},
                approved_input_schema=SCHEMA,
            )
    assert len(attempts) == 1
    assert not any(payload.get("method") == "tools/list" for _, payload in requests)


@pytest.mark.parametrize("status", [301, 302, 307, 308, 401, 403])
@pytest.mark.parametrize("phase", ["server/discover", "tools/call"])
async def test_rejected_discovery_never_downgrades_or_follows_redirects(monkeypatch, status, phase):
    async def intercept(request, payload):
        if payload.get("method") != phase:
            return None
        return httpx2.Response(
            status,
            headers={
                "Location": "https://other.example/stolen",
                "WWW-Authenticate": 'Bearer error="insufficient_scope", scope="read write"',
            },
        )

    async with wire(monkeypatch, intercept=intercept) as (client, _calls, requests):
        with pytest.raises(McpClientError) as caught:
            if phase == "server/discover":
                await client.discover("https://wire.example/mcp", headers={"Authorization": "Bearer secret"})
            else:
                await client.call_tool(
                    "https://wire.example/mcp",
                    remote_tool_name="read",
                    arguments={"account": "a"},
                    approved_input_schema=SCHEMA,
                    headers={"Authorization": "Bearer secret"},
                )
    assert caught.value.status_code == status
    if status == 403:
        assert caught.value.required_scopes == "read write"
    assert [payload["method"] for _, payload in requests] == (
        ["server/discover"] if phase == "server/discover" else ["server/discover", "tools/call"]
    )
    assert all(request.url.host == "wire.example" for request, _ in requests)


async def test_pagination_keeps_empty_cursor_and_private_shortest_freshness(monkeypatch):
    cursors = []
    pages = [
        types.ListToolsResult(
            tools=[types.Tool(name="zeta", input_schema={"type": "object"})],
            next_cursor="two",
            ttl_ms=60000,
            cache_scope="public",
        ),
        types.ListToolsResult(tools=[], next_cursor="", ttl_ms=5000, cache_scope="private"),
        types.ListToolsResult(
            tools=[types.Tool(name="alpha", input_schema={"type": "object"})], ttl_ms=10000, cache_scope="public"
        ),
    ]

    async def list_handler(ctx, params):
        cursors.append(params.cursor)
        return pages[len(cursors) - 1]

    async with wire(monkeypatch, list_handler=list_handler) as (client, _calls, _requests):
        result = await client.discover("https://wire.example/mcp")
    assert cursors == [None, "two", ""]
    assert [tool.remote_tool_name for tool in result.tools] == ["alpha", "zeta"]
    assert (result.cache_ttl_ms, result.cache_scope) == (5000, "private")


@pytest.mark.parametrize("problem", ["repeat", "invalid_schema", "negative_ttl", "failure"])
async def test_later_page_failure_never_publishes_partial_catalog(monkeypatch, problem):
    count = 0

    async def intercept(request, payload):
        nonlocal count
        if payload.get("method") != "tools/list":
            return None
        count += 1
        result = {"resultType": "complete", "tools": [], "ttlMs": 5000, "cacheScope": "private"}
        body = {"jsonrpc": "2.0", "id": payload["id"], "result": result}
        if count == 1:
            result.update(tools=[{"name": "valid", "inputSchema": {"type": "object"}}], nextCursor="two")
        elif problem == "repeat":
            result["nextCursor"] = "two"
        elif problem == "invalid_schema":
            result["tools"] = [{"name": "invalid", "inputSchema": {"type": "array"}}]
        elif problem == "negative_ttl":
            result["ttlMs"] = -1
        else:
            body = {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "error": {"code": -32603, "message": "later page unavailable"},
            }
        return httpx2.Response(200, json=body)

    async with wire(monkeypatch, intercept=intercept) as (client, _calls, _requests):
        with pytest.raises(McpClientError) as caught:
            await client.discover("https://wire.example/mcp")
    assert count == 2, str(caught.value)


async def test_pagination_deadline_closes_transport(monkeypatch):
    started = asyncio.Event()
    deadline = asyncio.timeout(None)

    async def list_handler(ctx, params):
        started.set()
        deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    async with wire(monkeypatch, list_handler=list_handler) as (client, _calls, _requests):
        routed_transport = client_module.public_http2_transport
        transports: list[_CloseRecordingTransport] = []

        def per_client_transport():
            transport = _CloseRecordingTransport(routed_transport())
            transports.append(transport)
            return transport

        monkeypatch.setattr(client_module, "public_http2_transport", per_client_transport)
        monkeypatch.setattr(
            client_module,
            "asyncio",
            SimpleNamespace(timeout=lambda _seconds: deadline, Event=asyncio.Event, TaskGroup=asyncio.TaskGroup),
        )
        with pytest.raises(McpRequestTimeoutError):
            await client.discover("https://wire.example/mcp")
        # Closing an HTTP client closes its transport, so every client the timed-out discovery opened was closed.
        assert started.is_set() and transports and all(transport.closed for transport in transports)


@pytest.mark.parametrize(
    "ttl,scope", [(-1, "private"), (True, "private"), (1.5, "private"), (None, "private"), (1, "shared")]
)
async def test_modern_cache_hints_reject_coercion_before_sdk_normalization(monkeypatch, ttl, scope):
    async def intercept(request, payload):
        if payload.get("method") == "tools/list":
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"resultType": "complete", "tools": [], "ttlMs": ttl, "cacheScope": scope},
                },
            )

    async with wire(monkeypatch, intercept=intercept) as (client, _calls, _requests):
        with pytest.raises(McpClientError, match="MCP cache hints require"):
            await client.discover("https://wire.example/mcp")


@pytest.mark.parametrize("method", ["discover", "call_tool", "list_resources", "read_resource"])
async def test_programming_errors_propagate_without_becoming_provider_failures(monkeypatch, method):
    fault = TypeError("local adapter programmer defect")

    async def broken(*args, **kwargs):
        raise fault

    async with wire(monkeypatch) as (client, _calls, _requests):
        if method == "discover":
            monkeypatch.setattr(client_module, "negotiate", broken)
            with pytest.raises(ExceptionGroup) as caught:
                await client.discover("https://wire.example/mcp")

            def leaves(error):
                return (
                    [leaf for child in error.exceptions for leaf in leaves(child)]
                    if isinstance(error, BaseExceptionGroup)
                    else [error]
                )

            assert leaves(caught.value) == [fault]
        else:
            monkeypatch.setattr(client, "_request_session", broken)
            kwargs = {
                "call_tool": {"remote_tool_name": "read", "arguments": {}},
                "list_resources": {"kind": "resources"},
                "read_resource": {"uri": "docs://example"},
            }[method]
            with pytest.raises(TypeError) as caught:
                await getattr(client, method)("https://wire.example/mcp", **kwargs)
            assert caught.value is fault


@pytest.mark.parametrize("grouped", [False, True])
async def test_local_value_error_and_mixed_exception_group_are_not_protocol_failures(monkeypatch, grouped):
    fault = ValueError("local catalog callback defect")
    error = ExceptionGroup("request and local callback", [httpx2.ReadError("remote lost"), fault]) if grouped else fault

    async def broken(*args, **kwargs):
        raise error

    async with wire(monkeypatch) as (client, _calls, _requests):
        monkeypatch.setattr(client, "_request_session", broken)
        with pytest.raises(type(error)) as caught:
            await client.call_tool("https://wire.example/mcp", remote_tool_name="read", arguments={})
        assert caught.value is error


@pytest.mark.parametrize("malformed", ["json", "dto"])
async def test_malformed_remote_wire_still_reports_protocol_failure(monkeypatch, malformed):
    async def intercept(request, payload):
        if payload.get("method") == "tools/list":
            if malformed == "json":
                return httpx2.Response(200, headers={"Content-Type": "application/json"}, content=b"not json")
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"resultType": "complete", "ttlMs": 1, "cacheScope": "private", "tools": [{"name": 123}]},
                },
            )

    async with wire(monkeypatch, intercept=intercept) as (client, _calls, _requests):
        with pytest.raises(McpClientError):
            await client.discover("https://wire.example/mcp")


@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
@pytest.mark.parametrize(
    "annotations",
    [
        {"readOnlyHint": "true"},
        {"readOnlyHint": 1},
        {"readOnlyHint": None},
        {"destructiveHint": 0},
        {"idempotentHint": "false"},
        {"openWorldHint": None},
        {"read_only_hint": True},
    ],
)
async def test_annotation_flags_reject_coercion_before_sdk_approval_metadata(monkeypatch, version, annotations):
    async def intercept(request, payload):
        if payload.get("method") == "tools/list":
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "ttlMs": 1,
                        "cacheScope": "private",
                        "tools": [
                            {"name": "valid", "inputSchema": {"type": "object"}},
                            {"name": "malformed", "inputSchema": {"type": "object"}, "annotations": annotations},
                        ],
                    },
                },
            )

    async with wire(monkeypatch, version=version, intercept=intercept) as (client, _calls, _requests):
        with pytest.raises(McpClientError, match="MCP tool annotation"):
            await client.discover("https://wire.example/mcp")


@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
async def test_unsupported_negotiation_versions_are_typed_remote_failures(monkeypatch, version):
    async def intercept(request, payload):
        if version == "2025-11-25" and payload.get("method") == "initialize":
            result = {
                "protocolVersion": "2099-01-01",
                "capabilities": {},
                "serverInfo": {"name": "unknown", "version": "1"},
            }
        elif version == "2026-07-28" and payload.get("method") == "server/discover":
            result = {
                "supportedVersions": ["2099-01-01"],
                "capabilities": {},
                "ttlMs": 0,
                "cacheScope": "private",
                "resultType": "complete",
            }
        else:
            return None
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    async with wire(monkeypatch, version=version, intercept=intercept) as (client, _calls, _requests):
        with pytest.raises(McpClientError, match="unsupported legacy protocolVersion|no mutually supported modern"):
            await client.discover("https://wire.example/mcp")


async def test_idle_session_eviction_respects_capacity_deadline_when_remote_delete_hangs(monkeypatch):
    from agentflow_core.mcp.session_pool import McpSessionScope, close_mcp_sessions, current_session_pool

    deleting = asyncio.Event()
    release = asyncio.Event()

    async def intercept(request, payload):
        if request.method == "DELETE":
            deleting.set()
            await release.wait()
            return httpx2.Response(200)

    async with wire(monkeypatch, version="2025-11-25", stateless=False, intercept=intercept):
        pool = current_session_pool()
        pool.capacity = 1
        pool.capacity_wait_seconds = 0
        clients = [
            client_module.StreamableHttpMcpClient(
                session_scope=McpSessionScope("tenant", "user", conversation, "agent", "server"),
            )
            for conversation in ("first", "second")
        ]

        async def call(client):
            return await client.call_tool(
                "https://wire.example/mcp", remote_tool_name="read", arguments={"account": "a"}
            )

        borrower = None
        try:
            await call(clients[0])
            borrower = asyncio.create_task(call(clients[1]))
            async with asyncio.timeout(10):
                await deleting.wait()
            # The remote cleanup has started. With no capacity-wait budget the new call must
            # already have failed locally, rather than joining an unresponsive DELETE request.
            assert borrower.done()
            with pytest.raises(RuntimeError, match="MCP session capacity reached"):
                await borrower
        finally:
            release.set()
            if borrower is not None:
                await asyncio.gather(borrower, return_exceptions=True)
            await close_mcp_sessions()
