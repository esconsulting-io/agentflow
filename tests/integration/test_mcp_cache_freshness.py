"""Modern freshness schedules background work without widening OAuth authority."""

from datetime import timedelta
import json
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from agentflow_core.config.settings import MCP_CATALOG_MAX_CACHE_SECONDS, MCP_TOOL_PROJECTION_MAX_STALE_SECONDS
from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from agentflow_core.mcp.service import McpService
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.integration.test_settings_catalog_read_leases import catalog_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("count", [1, 25])
async def test_refresh_hint_is_per_grant_and_bounded_while_stale_authority_still_expires(monkeypatch, count):
    async with catalog_fixture(monkeypatch, 1) as (db, ids, _body, _principal, suffix):
        server_id = ids[0]
        users = [f"auth0|freshness-{suffix}-{index}" for index in range(count)]
        grants = [str(uuid4()) for _ in users]
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM mcp_credentials WHERE server_id=:id"), {"id": server_id})
            await session.execute(text("UPDATE mcp_servers SET auth_type='oauth' WHERE id=:id"), {"id": server_id})
            await session.execute(
                text(
                    "INSERT INTO mcp_credentials (id,server_id,credential_scope,user_id,auth_type,status,"
                    "oauth_grant_id,encrypted_payload) "
                    "VALUES (:id,:server,'user',:user,'oauth','active',:grant,CAST(:payload AS jsonb))"
                ),
                [
                    {
                        "id": str(uuid4()),
                        "server": server_id,
                        "user": user,
                        "grant": grant,
                        "payload": json.dumps(
                            {"__type": "agentflow.encrypted_mcp_credentials.v1", "ciphertext": "fixture"}
                        ),
                    }
                    for user, grant in zip(users, grants, strict=True)
                ],
            )
            await session.commit()
        for user, grant in zip(users, grants, strict=True):
            discovery = McpDiscoveryResult(
                server_name="freshness",
                server_version="1",
                protocol_version="2026-07-28",
                catalog_digest="0" * 64,
                tools=(
                    DiscoveredMcpTool(
                        remote_tool_name="read",
                        title=None,
                        description="Read",
                        input_schema={"type": "object"},
                        output_schema=None,
                        digest="0" * 64,
                    ),
                ),
                cache_ttl_ms=0,
                cache_scope="private",
            )
            await McpService.replace_user_tool_access(
                server_id=server_id, user_id=user, credential_grant_id=grant, discovery=discovery
            )
        queries = []

        def observe(conn, cursor, statement, parameters, context, executemany):
            queries.append(statement)

        event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
        try:
            due = await McpService.list_oauth_projection_refresh_candidates(stale_after_seconds=900, limit=1000)
            assert {row.user_id for row in due if row.server_id == server_id} == set(users)
            assert len(queries) == 1
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", observe)
        long_lived = McpDiscoveryResult(
            server_name="freshness",
            server_version="1",
            protocol_version="2026-07-28",
            catalog_digest="0" * 64,
            tools=(
                DiscoveredMcpTool(
                    remote_tool_name="read",
                    title=None,
                    description="Read",
                    input_schema={"type": "object"},
                    output_schema=None,
                    digest="0" * 64,
                ),
            ),
            cache_ttl_ms=10**30,
            cache_scope="public",
        )
        await McpService.replace_user_tool_access(
            server_id=server_id, user_id=users[0], credential_grant_id=grants[0], discovery=long_lived
        )
        assert await McpService.user_tool_access_snapshot(
            server_id=server_id, user_id=users[0], credential_grant_id=grants[0]
        ) == frozenset({("read", "0" * 64)})
        assert not await McpService.user_tool_access_snapshot(
            server_id=server_id, user_id="auth0|unconnected", credential_grant_id=grants[0]
        )
        async with db.async_session_factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT tool_projection_refreshed_at,tool_projection_refresh_after "
                        "FROM mcp_credentials WHERE server_id=:id AND user_id=:user"
                    ),
                    {"id": server_id, "user": users[0]},
                )
            ).one()
            assert row.tool_projection_refresh_after - row.tool_projection_refreshed_at == timedelta(
                seconds=MCP_CATALOG_MAX_CACHE_SECONDS
            )
            await session.execute(
                text(
                    "UPDATE mcp_credentials SET tool_projection_refreshed_at=:expired "
                    "WHERE server_id=:id AND user_id=:user"
                ),
                {
                    "id": server_id,
                    "user": users[0],
                    "expired": utc_now_aware() - timedelta(seconds=MCP_TOOL_PROJECTION_MAX_STALE_SECONDS + 1),
                },
            )
            await session.commit()
        # A public freshness hint never extends the independent authorization cutoff.
        assert not await McpService.user_tool_access_snapshot(
            server_id=server_id, user_id=users[0], credential_grant_id=grants[0]
        )
        due = await McpService.list_oauth_projection_refresh_candidates(stale_after_seconds=900, limit=1000)
        assert users[0] not in {row.user_id for row in due if row.server_id == server_id}


async def test_non_oauth_freshness_and_notifications_share_bounded_worker_queue(monkeypatch):
    async with catalog_fixture(monkeypatch, 3) as (db, ids, _body, _principal, _suffix):
        now = utc_now_aware()
        async with db.async_session_factory() as session:
            for server_id, catalog in zip(
                ids,
                [
                    {"cache_ttl_ms": 0, "cache_scope": "public"},
                    {"cache_ttl_ms": 10**30, "cache_scope": "public"},
                    {"notification_token": "changed"},
                ],
                strict=True,
            ):
                await session.execute(
                    text(
                        "UPDATE mcp_servers SET last_catalog=CAST(:catalog AS jsonb), "
                        "last_discovered_at=:now WHERE id=:id"
                    ),
                    {"id": server_id, "catalog": json.dumps(catalog), "now": now},
                )
            await session.commit()
        due = {row.id for row in await McpService.list_notified_servers(limit=100)}
        assert set(ids) & due == {ids[0], ids[2]}


async def test_freshness_migration_preserves_populated_legacy_credentials(monkeypatch):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module("agentflow_core.migrations.versions.0444_mcp_cache_freshness")
    # Never committed: later tests on this worker share the database, and 0444 alone restores the column without 0460's
    # time zone.
    async with (
        catalog_fixture(monkeypatch, 1) as (db, ids, _body, _principal, _suffix),
        db.async_session_factory() as session,
    ):
        before = (
            await session.execute(
                text("SELECT id,server_id,credential_scope,auth_type,status FROM mcp_credentials WHERE server_id=:id"),
                {"id": ids[0]},
            )
        ).one()

        def round_trip(sync_session):
            operations = Operations(MigrationContext.configure(sync_session.connection()))
            with monkeypatch.context() as scoped:
                scoped.setattr(migration, "op", operations)
                migration.downgrade()
                # The old worker's explicit columns remain readable while freshness is absent.
                legacy = sync_session.execute(
                    text(
                        "SELECT id,server_id,credential_scope,auth_type,status FROM mcp_credentials WHERE server_id=:id"
                    ),
                    {"id": ids[0]},
                ).one()
                assert legacy == before
                migration.upgrade()

        await session.run_sync(round_trip)
        after = (
            await session.execute(
                text(
                    "SELECT id,server_id,credential_scope,auth_type,status,"
                    "tool_projection_refresh_after FROM mcp_credentials WHERE server_id=:id"
                ),
                {"id": ids[0]},
            )
        ).one()
        assert tuple(after[:-1]) == tuple(before) and after.tool_projection_refresh_after is None
