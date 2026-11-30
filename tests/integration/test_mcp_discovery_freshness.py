"""In-flight remote discovery cannot publish evidence for a superseded server configuration."""

import asyncio
from dataclasses import replace
import uuid

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from framework.mcp.projection_refresh import refresh_projection_candidates
from framework.mcp.service import McpService, McpServiceError
from framework.services.tool_service import ToolService
from framework.utils.encryption import get_encryption_service
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("user_scoped", [False, True], ids=["authoritative", "user-projection"])
@pytest.mark.parametrize("edit", ["endpoint", "disable", "auth", "client-secret"])
async def test_discovery_rejects_server_edits_before_publishing_catalog_or_projection(
    processing_tenant, monkeypatch: pytest.MonkeyPatch, user_scoped: bool, edit: str
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "12" * 32)
    get_encryption_service.cache_clear()
    server = await McpService.create_server(
        name=f"fence_{uuid.uuid4().hex[:12]}",
        display_name="Discovery fence",
        endpoint_url="https://old.example.com/mcp",
        auth_type="oauth",
        allowed_credential_scopes=("user",),
        default_credential_scope="user",
        oauth_issuer="https://auth.example.com",
        oauth_client_id="fixture",
        oauth_client_secret="old-secret",
    )
    user_id = canonical_test_user_id("discovery-fence")

    def catalog(digest: str) -> McpDiscoveryResult:
        return McpDiscoveryResult(
            "fence",
            "1",
            "2025-11-25",
            [DiscoveredMcpTool("alpha", "Alpha", None, {"type": "object"}, None, digest * 64)],
            digest * 64,
        )

    started = asyncio.Event()
    resume = asyncio.Event()
    task = None
    try:
        await McpService.update_server_catalog(server.id, discovery=catalog("a"), expected_server=server)
        imported = await McpService.import_tool(
            server_id=server.id,
            remote_tool_name="alpha",
            created_by_user_id=user_id,
            credential_scope_policy="user_required",
            available=True,
        )
        credential = await McpService.upsert_credential(
            server_id=server.id,
            credential_scope="user",
            user_id=user_id,
            auth_type="oauth",
            payload={"tokens": {"access_token": "fixture", "token_type": "Bearer"}},
        )

        async def discover(endpoint_url, *, headers=None):
            assert endpoint_url == server.endpoint_url
            started.set()
            await resume.wait()
            return catalog("b")

        monkeypatch.setattr(McpService._client, "discover", discover)
        if user_scoped:
            work = McpService.discover_user_tools(
                server.id,
                user_id=user_id,
                credential_grant_id=credential.oauth_grant_id,
            )
        else:
            work = McpService.discover_server(server.id)
        task = asyncio.create_task(work)
        async with asyncio.timeout(10):
            await started.wait()
            edits = {
                "endpoint": {"endpoint_url": "https://new.example.com/mcp"},
                "disable": {"available": False},
                "auth": {"auth_type": "none"},
                "client-secret": {"oauth_client_secret": "rotated-secret"},
            }
            edited = await McpService.update_server(server.id, **edits[edit])
            tool_before = await ToolService.get_tool(imported.id)
            resume.set()
            with pytest.raises(McpServiceError, match="server changed during discovery"):
                await task
        current = await McpService.get_server(server.id)
        tool_after = await ToolService.get_tool(imported.id)
        assert current == edited
        assert tool_after.configuration == tool_before.configuration
        unchanged_credential = await McpService.get_runtime_credential(
            server_id=server.id,
            credential_scope="user",
            user_id=user_id,
        )
        assert unchanged_credential.tool_projection_refreshed_at is None
        if edit == "client-secret":
            assert await McpService.get_server_oauth_client_secret(server.id) == "rotated-secret"
    finally:
        resume.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await McpService.delete_server(server.id)
        get_encryption_service.cache_clear()


@pytest.mark.protected_behavior("security-0361")
@pytest.mark.parametrize("concurrency", [1, 2], ids=["sequential", "concurrent"])
async def test_same_server_user_projection_batch_preserves_both_users_access(
    processing_tenant, monkeypatch: pytest.MonkeyPatch, concurrency: int
) -> None:
    """One user's catalog write must not invalidate another user's unchanged connection."""
    monkeypatch.setenv("ENCRYPTION_KEY", "12" * 32)
    get_encryption_service.cache_clear()
    server = await McpService.create_server(
        name=f"shared_{uuid.uuid4().hex[:12]}",
        display_name="Shared OAuth connection",
        endpoint_url="https://shared.example.com/mcp",
        auth_type="oauth",
        allowed_credential_scopes=("user",),
        default_credential_scope="user",
    )
    credentials = []
    users = [canonical_test_user_id(f"projection-batch-{index}") for index in range(2)]
    arrived = asyncio.Event()
    remote_calls = []
    try:
        for index, user in enumerate(users):
            credentials.append(
                await McpService.upsert_credential(
                    server_id=server.id,
                    credential_scope="user",
                    user_id=user,
                    auth_type="oauth",
                    payload={"tokens": {"access_token": f"fixture-{index}", "token_type": "Bearer"}},
                )
            )

        async def discover(endpoint_url, *, headers=None):
            assert endpoint_url == server.endpoint_url
            index = int(headers["Authorization"].removeprefix("Bearer fixture-"))
            remote_calls.append(index)
            if len(remote_calls) == 2:
                arrived.set()
            if concurrency == 2:
                await arrived.wait()
            name = ("alpha", "beta")[index]
            digest = ("a", "b")[index] * 64
            return McpDiscoveryResult(
                "shared",
                "1",
                "2025-11-25",
                [DiscoveredMcpTool(name, name.title(), None, {"type": "object"}, None, digest)],
                digest,
            )

        monkeypatch.setattr(McpService._client, "discover", discover)
        async with asyncio.timeout(10):
            assert (
                await refresh_projection_candidates(
                    credentials=credentials, tenant_id=processing_tenant, concurrency=concurrency, reason="background"
                )
                == 2
            )
        assert sorted(remote_calls) == [0, 1]
        current = await McpService.get_server(server.id)
        assert [tool["remote_tool_name"] for tool in current.last_catalog["tools"]] == ["alpha", "beta"]
        db = await get_database()
        async with db.async_session_factory() as session:
            access = await session.execute(
                sa.text("SELECT user_id, remote_tool_name FROM mcp_user_tool_access WHERE server_id = :server_id"),
                {"server_id": server.id},
            )
            assert {(row.user_id, row.remote_tool_name) for row in access} == {(users[0], "alpha"), (users[1], "beta")}
        for user in users:
            credential = await McpService.get_runtime_credential(
                server_id=server.id, credential_scope="user", user_id=user
            )
            assert credential.status == "active"
            assert credential.tool_projection_refreshed_at is not None
    finally:
        await McpService.delete_server(server.id)
        get_encryption_service.cache_clear()


@pytest.mark.parametrize("fingerprint", [None, "0" * 64], ids=["missing", "mismatched"])
async def test_discovery_requires_a_matching_connection_snapshot(processing_tenant, fingerprint) -> None:
    server = await McpService.create_server(
        name=f"snapshot_{uuid.uuid4().hex[:12]}",
        display_name="Snapshot required",
        endpoint_url="https://snapshot.example.com/mcp",
    )
    discovery = McpDiscoveryResult("snapshot", "1", "2025-11-25", [], "a" * 64)
    try:
        with pytest.raises(McpServiceError, match="server changed during discovery"):
            await McpService.update_server_catalog(
                server.id,
                discovery=discovery,
                expected_server=replace(server, discovery_configuration_fingerprint=fingerprint),
            )
        assert await McpService.get_server(server.id) == server
    finally:
        await McpService.delete_server(server.id)


async def test_catalog_notification_expires_only_bound_user_and_rejects_pre_notification_discovery(
    processing_tenant, monkeypatch
):
    monkeypatch.setenv("ENCRYPTION_KEY", "12" * 32)
    get_encryption_service.cache_clear()
    server = await McpService.create_server(
        name=f"notify_{uuid.uuid4().hex[:12]}",
        display_name="Notification scopes",
        endpoint_url="https://notification.example.com/mcp",
        auth_type="oauth",
        allowed_credential_scopes=("user",),
        default_credential_scope="user",
    )
    discovery = McpDiscoveryResult("notification", "1", "2025-11-25", [], "a" * 64)
    users = [canonical_test_user_id(f"notification-owner-{index}") for index in range(2)]
    credentials = []
    try:
        for user in users:
            credential = await McpService.upsert_credential(
                server_id=server.id,
                credential_scope="user",
                user_id=user,
                auth_type="oauth",
                payload={"tokens": {"access_token": "fixture-notification", "token_type": "Bearer"}},
            )
            credentials.append(credential)
            await McpService.replace_user_tool_access(
                server_id=server.id,
                user_id=user,
                credential_grant_id=credential.oauth_grant_id,
                discovery=discovery,
            )
        await McpService.invalidate_notified_catalog(
            server_id=server.id, credential_id=credentials[0].id, endpoint="https://obsolete.example.com/mcp"
        )
        untouched = await McpService.get_runtime_credential(
            server_id=server.id, credential_scope="user", user_id=users[0]
        )
        assert untouched.tool_projection_refreshed_at is not None
        await McpService.invalidate_notified_catalog(
            server_id=server.id, credential_id=credentials[0].id, endpoint=server.endpoint_url
        )
        expired = await McpService.get_runtime_credential(
            server_id=server.id, credential_scope="user", user_id=users[0]
        )
        other = await McpService.get_runtime_credential(server_id=server.id, credential_scope="user", user_id=users[1])
        assert expired.tool_projection_refreshed_at is None
        assert expired.status == other.status == "active"
        assert other.tool_projection_refreshed_at is not None
        assert (await McpService.get_server(server.id)).last_catalog is None
        with pytest.raises(McpServiceError, match="credential changed before its user tool projection was stored"):
            await McpService.replace_user_tool_access(
                server_id=server.id,
                user_id=users[0],
                credential_grant_id=expired.oauth_grant_id,
                discovery=discovery,
                expected_credential_updated_at=untouched.updated_at,
            )
        await McpService.replace_user_tool_access(
            server_id=server.id,
            user_id=users[0],
            credential_grant_id=expired.oauth_grant_id,
            discovery=discovery,
            expected_credential_updated_at=expired.updated_at,
        )
        fresh = await McpService.get_runtime_credential(server_id=server.id, credential_scope="user", user_id=users[0])
        assert fresh.tool_projection_refreshed_at is not None
    finally:
        await McpService.delete_server(server.id)
        get_encryption_service.cache_clear()
