from __future__ import annotations

import asyncio
import json
import os
import uuid

import httpx2 as httpx
import mcp_types as mcp_types
import pytest

from agentflow_core.mcp import client as mcp_client_module
from agentflow_core.mcp.session_pool import McpSessionScope, close_mcp_sessions, current_session_pool
from tests.fixtures.mcp_docs_server import MEMORY_DOC, McpNetwork, docs_server, running

TENANT = os.getenv("TENANT", "contoso")


@pytest.mark.asyncio
async def test_stateful_mcp_reuses_wire_session_only_for_same_conversation_and_credential(monkeypatch):
    server = docs_server(stateless=False)
    network = McpNetwork(monkeypatch, protocol="2025-11-25")
    network.apps["docs.example.com"] = server.streamable_http_app()
    endpoint = "https://docs.example.com/mcp"

    async def read(conversation, token):
        client = mcp_client_module.StreamableHttpMcpClient(
            session_scope=McpSessionScope(TENANT, "reader", conversation, None, "docs"), credential_id="grant"
        )
        result = await client.read_resource(endpoint, uri="notion://docs/memory", headers={"Authorization": token})
        assert result["contents"][0]["text"] == MEMORY_DOC

    async with running(server.session_manager):
        try:
            await asyncio.gather(read("first", "one"), read("first", "one"))
            await read("second", "one")
            await read("first", "rotated")
            await read("first", "one")  # The pre-rotation session has been retired.
            assert network.sent_methods().count("initialize") == 4
            requests = [req for req in network.requests if req.method == "POST" and b'"resources/read"' in req.content]
            sessions = [req.headers["mcp-session-id"] for req in requests]
            assert len(sessions) == 5 and sessions[0] == sessions[1]
            assert len(set(sessions)) == 4
            # SDK transport failures arrive on its owning task. The borrower must receive
            # the HTTP status for OAuth reauthorization without replaying its request.
            original = network.apps["docs.example.com"]

            async def reject(scope, receive, send):
                if scope["method"] == "POST" and b"mcp-session-id" in dict(scope["headers"]):
                    await send({"type": "http.response.start", "status": 401, "headers": []})
                    await send({"type": "http.response.body", "body": b""})
                    return
                await original(scope, receive, send)

            network.apps["docs.example.com"] = reject
            with pytest.raises(mcp_client_module.McpClientError) as rejected:
                async with asyncio.timeout(2):
                    await read("first", "one")
            assert rejected.value.status_code == 401
            network.apps["docs.example.com"] = original
            await read("first", "one")
            assert network.sent_methods().count("initialize") == 5

            # A rejected expired session is reinitialized and the pre-execution 404 is retried once.
            session_id = next(
                req.headers["mcp-session-id"]
                for req in reversed(network.requests)
                if req.method == "POST" and b'"resources/read"' in req.content
            )
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=original)) as admin:
                response = await admin.delete(endpoint, headers={"mcp-session-id": session_id})
                assert response.status_code == 200
            await read("first", "one")
            assert network.sent_methods().count("initialize") == 6
            pool = current_session_pool()
            pool.idle_seconds = 0
            await read("first", "one")
            # Observe the actual server DELETE after the last borrower's idle timeout.
            async with asyncio.timeout(2):
                while not any(
                    req.method == "DELETE" and req.headers.get("mcp-session-id") not in sessions + [session_id]
                    for req in network.requests
                ):
                    await asyncio.sleep(0.01)
            await read("first", "one")
            assert network.sent_methods().count("initialize") == 7
        finally:
            await close_mcp_sessions()


async def test_session_capacity_evicts_least_recently_used_and_waits_for_a_busy_borrower(monkeypatch):
    docs = docs_server(stateless=False)
    network = McpNetwork(monkeypatch, protocol="2025-11-25")
    network.apps["docs.example.com"] = docs.streamable_http_app()
    endpoint = "https://docs.example.com/mcp"
    pool = current_session_pool()
    pool.capacity = 2
    clients = {
        name: mcp_client_module.StreamableHttpMcpClient(
            session_scope=McpSessionScope(TENANT, "reader", name, None, "docs")
        )
        for name in ("a", "b", "c")
    }

    async def read(name):
        result = await clients[name].read_resource(endpoint, uri="notion://docs/memory")
        assert result["contents"][0]["text"] == MEMORY_DOC

    async with running(docs.session_manager):
        try:
            await read("a")
            await read("b")
            await read("a")
            await read("c")
            await read("a")
            assert network.sent_methods().count("initialize") == 3
            await read("b")
            assert network.sent_methods().count("initialize") == 4
        finally:
            await close_mcp_sessions()

        pool = current_session_pool()
        pool.capacity = 1
        entered = asyncio.Event()
        release = asyncio.Event()
        waiting = asyncio.Event()
        original_wait = pool.available.wait

        async def wait_for_capacity():
            waiting.set()
            await original_wait()

        monkeypatch.setattr(pool.available, "wait", wait_for_capacity)

        async def hold():
            async with clients["a"]._session(endpoint, headers=None):
                entered.set()
                await release.wait()

        try:
            holder = asyncio.create_task(hold())
            await entered.wait()
            borrower = asyncio.create_task(read("b"))
            await waiting.wait()
            assert not borrower.done()
            release.set()
            await holder
            await borrower
            assert network.sent_methods().count("initialize") == 6
        finally:
            release.set()
            await close_mcp_sessions()


@pytest.mark.parametrize("failure", ["session_404", "session_404_always", "rpc_spoof", "ambiguous_disconnect"])
async def test_session_retry_requires_matching_pre_execution_http404(monkeypatch, failure):
    """A committed write is never replayed merely because its result resembles session expiry."""
    server = docs_server(stateless=False)
    writes = 0

    @server.tool(name="commit_write")
    def commit_write() -> str:
        nonlocal writes
        writes += 1
        return "committed"

    network = McpNetwork(monkeypatch, protocol="2025-11-25")
    app = server.streamable_http_app()
    network.apps["writes.example.com"] = app
    endpoint = "https://writes.example.com/mcp"
    scope = McpSessionScope(TENANT, "writer", f"retry-{uuid.uuid4().hex}", None, "writes")
    client = mcp_client_module.StreamableHttpMcpClient(session_scope=scope)
    original_dispatch = httpx.ASGITransport.handle_async_request

    async def reply_after_commit(transport, request):
        if (
            failure == "session_404_always"
            and request.url.host == "writes.example.com"
            and request.method == "POST"
            and json.loads(request.content).get("method") == "tools/call"
        ):
            return httpx.Response(404, request=request)
        response = await original_dispatch(transport, request)
        if request.url.host != "writes.example.com" or request.method != "POST":
            return response
        payload = json.loads(request.content)
        if payload.get("method") != "tools/call" or failure == "session_404":
            return response
        # The real SDK server has already committed the write. Only the network reply changes.
        await response.aread()
        await response.aclose()
        if failure == "ambiguous_disconnect":
            raise httpx.ReadError("Connection lost after committing the write", request=request)
        return httpx.Response(
            200,
            request=request,
            json={"jsonrpc": "2.0", "id": payload["id"], "error": {"code": 32600, "message": "Session terminated"}},
        )

    monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", reply_after_commit)
    async with running(server.session_manager):
        try:
            await client.read_resource(endpoint, uri="notion://docs/memory")
            assert network.sent_methods().count("initialize") == 1
            if failure == "session_404":
                session_id = next(
                    req.headers["mcp-session-id"]
                    for req in reversed(network.requests)
                    if req.method == "POST" and b'"resources/read"' in req.content
                )
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as admin:
                    assert (await admin.delete(endpoint, headers={"mcp-session-id": session_id})).status_code == 200
                result = await client.call_tool(endpoint, remote_tool_name="commit_write", arguments={})
                assert result["content"][0]["text"] == "committed"
            else:
                with pytest.raises(mcp_client_module.McpClientError):
                    async with asyncio.timeout(3):
                        await client.call_tool(endpoint, remote_tool_name="commit_write", arguments={})
            assert writes == (0 if failure == "session_404_always" else 1)
            assert network.sent_methods().count("tools/call") == (2 if failure.startswith("session_404") else 1)
            assert network.sent_methods().count("initialize") == (2 if failure.startswith("session_404") else 1)
        finally:
            await close_mcp_sessions()
