from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast

import pytest

from framework.mcp.client import McpClientError, McpDiscoveryResult
import framework.mcp.projection_refresh as projection_refresh
from framework.mcp.projection_refresh import refresh_projection_candidates
from framework.mcp.service import McpService
from framework.workers import mcp_projection_refresh_worker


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
        assert kwargs["expected_credential_updated_at"] == credential.updated_at
        calls.append("replace")

    async def _provision(**_kwargs):  # noqa: ANN003, ANN202
        calls.append("provision")

    monkeypatch.setattr(projection_refresh, "get_database", _database)
    monkeypatch.setattr(
        projection_refresh,
        "headers_for_credential",
        lambda *_args, **_kwargs: {"Authorization": "Bearer user"},
    )
    monkeypatch.setattr(McpService, "discover_url", _discover)
    monkeypatch.setattr(McpService, "merge_user_discovery_into_catalog", _merge)
    monkeypatch.setattr(McpService, "replace_user_tool_access", _replace)
    monkeypatch.setattr(projection_refresh, "_provision_new_neutral_definitions", _provision)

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
    monkeypatch.setattr("framework.mcp.projection_refresh.refresh_user_projection", _refresh)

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
    monkeypatch.setattr("framework.mcp.projection_refresh.refresh_user_projection", _refresh)

    refreshed = await refresh_projection_candidates(
        credentials=cast(Any, candidates),
        tenant_id="tenant-a",
        concurrency=2,
        reason="test",
    )

    assert refreshed == 2


async def test_projection_worker_fetches_one_bounded_candidate_page(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = SimpleNamespace(id="credential-a", server_id="server-a")
    seen: dict[str, Any] = {}

    async def _candidates(**kwargs):  # noqa: ANN003, ANN202
        seen["query"] = kwargs
        return [candidate]

    async def _refresh(**kwargs):  # noqa: ANN003, ANN202
        seen["refresh"] = kwargs
        return 1

    monkeypatch.setattr(McpService, "list_oauth_projection_refresh_candidates", _candidates)
    monkeypatch.setattr(mcp_projection_refresh_worker, "refresh_projection_candidates", _refresh)

    assert (
        await mcp_projection_refresh_worker.poll_tenant(
            "tenant-a",
            stale_after_seconds=60,
            batch_size=7,
            concurrency=3,
        )
        == 1
    )
    assert seen["query"] == {"stale_after_seconds": 60, "limit": 7}
    assert seen["refresh"] == {
        "credentials": [candidate],
        "tenant_id": "tenant-a",
        "concurrency": 3,
        "reason": "background_worker",
    }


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
