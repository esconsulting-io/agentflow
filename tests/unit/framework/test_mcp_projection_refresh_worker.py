from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast

import pytest

import agentflow_core.integrations.mcp_projection_refresh as projection_refresh
from agentflow_core.integrations.mcp_projection_refresh import refresh_projection_candidates
from agentflow_core.mcp.client import McpDiscoveryResult
from agentflow_core.mcp.errors import McpClientError
from agentflow_core.mcp.service import McpService
from agentflow_core.workers import mcp_projection_refresh_worker
from tests.fixtures.redis_scripts import RegisteredScriptRedis


async def test_user_projection_refresh_merges_catalog_and_projection_in_one_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential = SimpleNamespace(
        id="credential-a",
        server_id="server-a",
        credential_scope="user",
        user_id="user-a",
        auth_type="oauth",
        status="active",
        oauth_grant_id="grant-a",
        refreshable=False,
        token_expires_at=None,
        updated_at=datetime(2026, 11, 30, tzinfo=timezone.utc),
    )
    server = SimpleNamespace(
        id="server-a",
        available=True,
        auth_type="oauth",
        endpoint_url="https://mcp.example.test/mcp",
        tenant_context_header=None,
    )
    discovery = McpDiscoveryResult(
        server_name="example",
        server_version="1",
        protocol_version="2025-06-18",
        catalog_digest="0" * 64,
        tools=(),
    )
    calls: list[str] = []

    class _Session:
        async def commit(self) -> None:
            calls.append("commit")

        @asynccontextmanager
        async def begin(self):  # noqa: ANN202
            # The owned transaction commits on clean exit; a raise skips the commit.
            yield
            await self.commit()

    session = _Session()

    class _SessionContext:
        async def __aenter__(self):  # noqa: ANN202
            return session

        async def __aexit__(self, *_args):  # noqa: ANN002, ANN202
            return None

    async def _database():  # noqa: ANN202
        return SimpleNamespace(async_session_factory=_SessionContext)

    async def _discover(_url, *, headers):  # noqa: ANN001, ANN202
        assert headers == {"Authorization": "Bearer user"}
        calls.append("discover")
        return discovery

    async def _merge(_server_id, **kwargs):  # noqa: ANN001, ANN003, ANN202
        assert kwargs["session"] is session
        assert kwargs["expected_server"] is server
        calls.append("merge")

    async def _replace(**kwargs):  # noqa: ANN003, ANN202
        assert kwargs["session"] is session
        assert kwargs["user_id"] == "user-a"
        assert kwargs["credential_grant_id"] == "grant-a"
        assert kwargs["observed_credential"] is credential
        calls.append("replace")

    async def _import_catalog_tools(**kwargs):  # noqa: ANN003, ANN202
        assert kwargs == {"server": server, "created_by_user_id": "user-a"}
        calls.append("provision")
        return []

    monkeypatch.setattr(projection_refresh, "get_database", _database)
    monkeypatch.setattr(
        projection_refresh,
        "headers_for_credential",
        lambda *_args, **_kwargs: {"Authorization": "Bearer user"},
    )
    monkeypatch.setattr(McpService, "discover_url", _discover)
    monkeypatch.setattr(McpService, "merge_user_discovery_into_catalog", _merge)
    monkeypatch.setattr(McpService, "replace_user_tool_access", _replace)
    monkeypatch.setattr(McpService, "import_catalog_tools", _import_catalog_tools)

    assert (
        await projection_refresh.refresh_user_projection(
            server=cast(Any, server),
            credential=cast(Any, credential),
            tenant_id="tenant-a",
            reason="test",
        )
        is discovery
    )
    assert calls == ["discover", "merge", "replace", "commit", "provision"]


async def test_user_projection_refresh_fences_provider_401_to_the_exact_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential = SimpleNamespace(
        id="credential-a",
        server_id="server-a",
        credential_scope="user",
        user_id="user-a",
        auth_type="oauth",
        status="active",
        oauth_grant_id="grant-a",
        refreshable=False,
        token_expires_at=None,
    )
    server = SimpleNamespace(
        id="server-a",
        name="Example",
        available=True,
        auth_type="oauth",
        endpoint_url="https://mcp.example.test/mcp",
        tenant_context_header=None,
    )
    marked: list[dict[str, Any]] = []

    async def _discover(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        raise McpClientError("unauthorized", status_code=401)

    async def _mark(**kwargs):  # noqa: ANN003, ANN202
        marked.append(kwargs)
        return True

    monkeypatch.setattr(projection_refresh, "headers_for_credential", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(McpService, "discover_url", _discover)
    monkeypatch.setattr(McpService, "set_oauth_grant_needs_reauth", _mark)

    with pytest.raises(McpClientError):
        await projection_refresh.refresh_user_projection(
            server=cast(Any, server),
            credential=cast(Any, credential),
            tenant_id="tenant-a",
            reason="test",
        )
    assert marked == [{"server_id": "server-a", "credential_id": "credential-a", "oauth_grant_id": "grant-a"}]


async def test_projection_refresh_batch_uses_one_server_query_and_bounded_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidates = [SimpleNamespace(id=f"credential-{index}", server_id=f"server-{index}") for index in range(6)]
    servers = [SimpleNamespace(id=candidate.server_id) for candidate in candidates]
    active = 0
    peak = 0
    server_queries = 0

    async def _servers(server_ids):  # noqa: ANN001, ANN202
        nonlocal server_queries
        server_queries += 1
        assert set(server_ids) == {candidate.server_id for candidate in candidates}
        return servers

    async def _refresh(**_kwargs: Any) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1

    monkeypatch.setattr(McpService, "list_servers_by_ids", _servers)
    monkeypatch.setattr("agentflow_core.integrations.mcp_projection_refresh.refresh_user_projection", _refresh)

    refreshed = await refresh_projection_candidates(
        credentials=cast(Any, candidates),
        tenant_id="tenant-a",
        concurrency=2,
        reason="test",
    )

    assert refreshed == 6
    assert server_queries == 1
    assert peak == 2


async def test_projection_refresh_batch_isolates_one_grant_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    candidates = [SimpleNamespace(id=f"credential-{index}", server_id=f"server-{index}") for index in range(3)]
    servers = [SimpleNamespace(id=candidate.server_id) for candidate in candidates]

    async def _servers(_server_ids):  # noqa: ANN001, ANN202
        return servers

    async def _refresh(*, credential, **_kwargs):  # noqa: ANN001, ANN003, ANN202
        if credential.id == "credential-1":
            raise RuntimeError("provider unavailable")

    monkeypatch.setattr(McpService, "list_servers_by_ids", _servers)
    monkeypatch.setattr("agentflow_core.integrations.mcp_projection_refresh.refresh_user_projection", _refresh)

    refreshed = await refresh_projection_candidates(
        credentials=cast(Any, candidates),
        tenant_id="tenant-a",
        concurrency=2,
        reason="test",
    )

    assert refreshed == 2


async def test_projection_worker_skips_a_tenant_already_claimed_by_another_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Redis:
        async def set(self, *_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
            return False

    async def _redis() -> _Redis:
        return _Redis()

    async def _must_not_query(**_kwargs):  # noqa: ANN003, ANN202
        raise AssertionError("a replica without the tenant lease must not query candidates")

    monkeypatch.setattr(mcp_projection_refresh_worker, "get_shared_redis", _redis)
    monkeypatch.setattr(McpService, "list_oauth_projection_refresh_candidates", _must_not_query)

    assert await mcp_projection_refresh_worker.poll_tenant("tenant-a") == 0


async def test_projection_worker_does_not_stampede_when_redis_lease_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Redis:
        async def set(self, *_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
            raise ConnectionError("redis unavailable")

    async def _redis() -> _Redis:
        return _Redis()

    async def _must_not_query(**_kwargs):  # noqa: ANN003, ANN202
        raise AssertionError("a replica without a distributed lease must not query candidates")

    monkeypatch.setattr(mcp_projection_refresh_worker, "get_shared_redis", _redis)
    monkeypatch.setattr(McpService, "list_oauth_projection_refresh_candidates", _must_not_query)

    assert await mcp_projection_refresh_worker.poll_tenant("tenant-a") == 0


@pytest.fixture
def notified_poll(monkeypatch):
    """Control provider scheduling while preserving the worker's real deadline and task ownership."""
    worker = mcp_projection_refresh_worker
    lease = SimpleNamespace(owner=None, released=[], values=[])

    async def acquire(_key, owner, **kwargs):
        lease.owner = owner
        lease.values.append(kwargs)
        return True

    async def release(script, _count, _key, owner):
        assert "redis.call('get', KEYS[1]) == ARGV[1]" in script
        lease.released.append(owner)
        if lease.owner == owner:
            lease.owner = None

    class LeaseRedis(RegisteredScriptRedis):
        set = staticmethod(acquire)
        eval = staticmethod(release)

    async def redis():
        return LeaseRedis()

    async def candidates(**_kwargs):
        return []

    async def projections(**_kwargs):
        return 0

    async def credentials(_ids):
        return {}

    async def invalidate():
        return None

    monkeypatch.setattr(worker, "get_shared_redis", redis)
    monkeypatch.setattr(worker, "refresh_projection_candidates", projections)
    monkeypatch.setattr(McpService, "list_oauth_projection_refresh_candidates", candidates)
    monkeypatch.setattr(McpService, "list_tenant_runtime_credentials", credentials)
    monkeypatch.setattr(worker, "get_agent_registry", lambda: SimpleNamespace(invalidate_cache=invalidate))
    return lease


async def test_notified_catalog_refresh_caps_concurrency_and_isolates_provider_failure(monkeypatch, notified_poll):
    servers = [
        SimpleNamespace(id=str(i), auth_type="none", tenant_context_header=None, endpoint_url=str(i)) for i in range(6)
    ]
    active = peak = 0
    started = asyncio.Event()
    release = asyncio.Event()
    updated = []

    async def listed(**_kwargs):
        return servers

    async def discover(url, **_kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 2:
            started.set()
        try:
            await release.wait()
            if url == "1":
                raise McpClientError("one provider failed")
            return url
        finally:
            active -= 1

    async def update(server_id, *, discovery, expected_server):
        assert discovery == server_id and expected_server is servers[int(server_id)]
        updated.append(server_id)

    monkeypatch.setattr(McpService, "list_notified_servers", listed)
    monkeypatch.setattr(McpService, "discover_url", discover)
    monkeypatch.setattr(McpService, "update_server_catalog", update)
    task = asyncio.create_task(mcp_projection_refresh_worker.poll_tenant("tenant-a", concurrency=2))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert peak == 2
    finally:
        release.set()
    assert await task == 5
    assert set(updated) == {"0", "2", "3", "4", "5"} and peak == 2
    assert notified_poll.owner is None and len(notified_poll.released) == 1


@pytest.mark.parametrize("phase", ["oauth", "catalog"])
async def test_poll_deadline_cancels_provider_closes_transport_and_releases_lease(monkeypatch, notified_poll, phase):
    import httpx2

    from agentflow_core.mcp import client as client_module

    worker = mcp_projection_refresh_worker
    cancelled = asyncio.Event()
    closed = asyncio.Event()
    entered = asyncio.Event()
    pending = {"notification"}

    class Transport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def aclose(self):
            closed.set()

    async def allowed(url):
        return url

    async def listed(**_kwargs):
        return [
            SimpleNamespace(
                id="notification",
                auth_type="none",
                tenant_context_header=None,
                endpoint_url="https://worker.example/mcp",
            )
        ]

    async def updated(server_id, **_kwargs):
        pending.remove(server_id)

    async def blocked_oauth(**_kwargs):
        # Actual HTTPX transport ownership also applies to token/discovery work in the OAuth phase.
        async with httpx2.AsyncClient(transport=Transport()) as http:
            await http.get("https://worker.example/oauth")
        return 0

    original_timeout_at = asyncio.timeout_at
    deadlines = []
    timeouts = []

    def controlled_timeout(deadline):
        deadlines.append(deadline)
        timeout = original_timeout_at(None)
        timeouts.append(timeout)
        return timeout

    monkeypatch.setattr(worker.asyncio, "timeout_at", controlled_timeout)
    monkeypatch.setattr(client_module, "assert_url_fetch_allowed", allowed)
    monkeypatch.setattr(client_module, "public_http2_transport", Transport)
    monkeypatch.setattr(McpService, "list_notified_servers", listed)
    monkeypatch.setattr(McpService, "update_server_catalog", updated)
    if phase == "oauth":
        monkeypatch.setattr(worker, "refresh_projection_candidates", blocked_oauth)
    started_at = asyncio.get_running_loop().time()
    task = asyncio.create_task(worker.poll_tenant("tenant-a", concurrency=1))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        if timeouts:
            timeouts[0].reschedule(asyncio.get_running_loop().time())
        assert await asyncio.wait_for(task, timeout=1) == 0
        assert len(timeouts) == 1
        assert started_at <= deadlines[0] <= started_at + worker._POLL_LEASE_SECONDS - 59
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert entered.is_set() and cancelled.is_set() and closed.is_set()
    assert pending == {"notification"}
    assert notified_poll.owner is None and len(notified_poll.released) == 1


async def test_poll_external_cancellation_does_not_release_a_successor_lease(monkeypatch, notified_poll):
    entered = asyncio.Event()

    async def projections(**_kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(mcp_projection_refresh_worker, "refresh_projection_candidates", projections)
    task = asyncio.create_task(mcp_projection_refresh_worker.poll_tenant("tenant-a"))
    await entered.wait()
    original_owner = notified_poll.owner
    notified_poll.owner = "successor"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert notified_poll.released == [original_owner] and notified_poll.owner == "successor"
