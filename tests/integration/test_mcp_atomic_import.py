"""Real PostgreSQL rollback and administrator-choice protection during auto-import."""

import asyncio
from unittest.mock import AsyncMock
import uuid

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from framework.mcp.models import index_imported_mcp_tools
from framework.mcp.service import McpService, McpServiceError
from framework.services.tool_service import ToolService
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_auto_import_rolls_back_failed_insert_and_retries_available_without_changing_existing_tools(
    processing_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    suffix = uuid.uuid4().hex[:12]
    server = await McpService.create_server(
        name=f"atomic_{suffix}",
        display_name="Atomic import",
        endpoint_url="https://mcp.example.com/mcp",
        allowed_credential_scopes=("tenant",),
        default_credential_scope="tenant",
    )
    user_id = canonical_test_user_id("svc|mcp-atomic", kind="service")
    discovery = McpDiscoveryResult(
        "atomic",
        "1",
        "2025-11-25",
        [
            DiscoveredMcpTool(name, name, name, {"type": "object"}, None, digest * 64)
            for name, digest in [("disabled", "a"), ("archived", "b"), ("new", "c"), ("other", "d")]
        ],
        "c" * 64,
    )
    try:
        await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
        disabled = await McpService.import_tool(
            server_id=server.id,
            remote_tool_name="disabled",
            created_by_user_id=user_id,
            credential_scope_policy="tenant_required",
        )
        disabled = await ToolService.update_tool(
            disabled.id, configuration_patch={"require_approval": False, "execution_timeout": 45.0}
        )
        archived = await McpService.import_tool(
            server_id=server.id,
            remote_tool_name="archived",
            created_by_user_id=user_id,
            credential_scope_policy="tenant_required",
        )
        await ToolService.archive_tool(archived.id)
        archived = await ToolService.get_tool(archived.id)
        insert = ToolService.insert_mcp_tools_in_session
        failed_once = False

        async def fail_after_insert(session, tools):
            nonlocal failed_once
            await insert(session, tools)
            if not failed_once:
                failed_once = True
                raise RuntimeError("failure after SQL insertion before commit")

        monkeypatch.setattr(ToolService, "insert_mcp_tools_in_session", fail_after_insert)
        activate = AsyncMock(side_effect=AssertionError("auto-import must insert available tools atomically"))
        monkeypatch.setattr(ToolService, "set_tool_available", activate)
        kwargs = {
            "server": server,
            "discovery": discovery,
            "created_by_user_id": user_id,
            "credential_scope_policy": "tenant_required",
        }
        with pytest.raises(RuntimeError, match="failure after SQL insertion before commit"):
            await McpService.import_catalog_tools(**kwargs)
        rows = index_imported_mcp_tools(await McpService.list_imported_tools(server.id, include_deleted=True))
        assert set(rows) == {"disabled", "archived"}
        assert rows["disabled"].tool.id == disabled.id
        assert rows["disabled"].tool == disabled
        assert rows["archived"].tool == archived
        assert await McpService.import_catalog_tools(**kwargs) == [f"mcp_{server.name}_new", f"mcp_{server.name}_other"]
        rows = index_imported_mcp_tools(await McpService.list_imported_tools(server.id, include_deleted=True))
        assert set(rows) == {"disabled", "archived", "new", "other"}
        assert rows["disabled"].tool == disabled
        assert rows["archived"].tool == archived
        assert (rows["new"].tool.available, rows["new"].tool.archived_at) == (True, None)
        assert await McpService.import_catalog_tools(**kwargs) == []
        activate.assert_not_awaited()
        async with (await get_database()).async_session_factory() as session:
            assignments = await session.scalar(
                sa.text("SELECT count(*) FROM agent_tools WHERE tool_id = CAST(:tool_id AS uuid)"),
                {"tool_id": rows["new"].tool.id},
            )
        assert assignments == 0
    finally:
        await McpService.delete_server(server.id)


@pytest.mark.parametrize("mode", ["single", "catalog"])
async def test_import_refresh_same_tool_uses_current_catalog_after_concurrent_refresh(
    processing_tenant, mode, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    server = await McpService.create_server(
        name=f"race_{uuid.uuid4().hex[:12]}",
        display_name="Import race",
        endpoint_url="https://mcp.example.com/mcp",
        allowed_credential_scopes=("tenant",),
        default_credential_scope="tenant",
    )

    def discovery(digest):
        schema = {"type": "object", "properties": {"revision": {"const": digest}}}
        return McpDiscoveryResult(
            "race",
            "1",
            "2025-11-25",
            [DiscoveredMcpTool("alpha", "alpha", "alpha", schema, None, digest * 64)],
            digest * 64,
        )

    catalog_read = asyncio.Event()
    resume_import = asyncio.Event()
    create = ToolService.create_mcp_tool
    bulk_insert = ToolService.insert_mcp_tools_in_session
    get_server = McpService.get_server

    async def observed_get_server(*args, **kwargs):
        result = await get_server(*args, **kwargs)
        catalog_read.set()
        return result

    async def paused_create(**kwargs):
        await resume_import.wait()
        return await create(**kwargs)

    async def paused_insert(session, tools):
        await resume_import.wait()
        await bulk_insert(session, tools)

    task = None
    try:
        await McpService.update_server_catalog(server.id, discovery=discovery("a"), expected_server=server)
        monkeypatch.setattr(ToolService, "create_mcp_tool", paused_create)
        monkeypatch.setattr(ToolService, "insert_mcp_tools_in_session", paused_insert)
        monkeypatch.setattr(McpService, "get_server", observed_get_server)
        db = await get_database()
        async with db.async_session_factory() as owner:
            await owner.execute(sa.text("SELECT id FROM mcp_servers WHERE id = :id FOR UPDATE"), {"id": server.id})
            kwargs = {
                "created_by_user_id": canonical_test_user_id("svc|mcp-race", kind="service"),
                "credential_scope_policy": "tenant_required",
            }
            task = asyncio.create_task(
                McpService.import_tool(server_id=server.id, remote_tool_name="alpha", **kwargs)
                if mode == "single"
                else McpService.import_catalog_tools(server=server, discovery=discovery("a"), **kwargs)
            )

            async def reached_read_or_lock():
                # Observe PostgreSQL blocking directly; scheduling delays are not evidence of a lock.
                async with db.async_session_factory() as observer:
                    while not catalog_read.is_set():
                        blocked = await observer.scalar(
                            sa.text("""
                            SELECT EXISTS (
                                SELECT 1 FROM pg_stat_activity
                                WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0
                            )
                        """)
                        )
                        await observer.commit()
                        if blocked:
                            return

            await asyncio.wait_for(reached_read_or_lock(), timeout=10)
            await McpService.update_server_catalog(
                server.id, discovery=discovery("b"), session=owner, expected_server=server
            )
            await owner.commit()
        resume_import.set()
        await asyncio.wait_for(task, timeout=10)
        rows = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert rows["alpha"].mcp.tool_digest == "b" * 64
        assert rows["alpha"].mcp.input_schema == discovery("b").tools[0].input_schema
    finally:
        resume_import.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await McpService.delete_server(server.id)


async def test_approval_edit_preserves_catalog_metadata_committed_while_waiting_for_tool_lock(
    processing_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from framework.services import tool_service as tool_service_module
    from framework.services.execution_guard import acquire_locks, tool_lock_key

    server = await McpService.create_server(
        name=f"approval_{uuid.uuid4().hex[:12]}",
        display_name="Approval race",
        endpoint_url="https://mcp.example.com/mcp",
        allowed_credential_scopes=("tenant",),
        default_credential_scope="tenant",
    )
    discovery = McpDiscoveryResult(
        "approval",
        "1",
        "2025-11-25",
        [DiscoveredMcpTool("alpha", "alpha", "alpha", {"type": "object"}, None, "a" * 64)],
        "a" * 64,
    )
    approval_task = None
    try:
        await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
        tool = await McpService.import_tool(
            server_id=server.id,
            remote_tool_name="alpha",
            created_by_user_id=canonical_test_user_id("svc|approval-race", kind="service"),
            credential_scope_policy="tenant_required",
        )
        lock_requested = asyncio.Event()

        async def observe_lock(session, keys):
            lock_requested.set()
            await acquire_locks(session, keys)

        monkeypatch.setattr(tool_service_module, "acquire_locks", observe_lock)
        async with asyncio.timeout(10):
            async with (await get_database()).async_session_factory() as editor:
                await acquire_locks(editor, [tool_lock_key(tool.name)])
                approval_task = asyncio.create_task(
                    ToolService.set_tool_approval_config(
                        tool.id,
                        require_approval=True,
                        approval_timeout=120,
                    )
                )
                await lock_requested.wait()
                await McpService.mark_imported_tools_catalog_status(
                    server.id,
                    catalog_status="needs_review",
                    session=editor,
                )
                await ToolService.update_tool(tool.id, configuration_patch={"execution_timeout": 45.0}, session=editor)
                await editor.commit()
            updated = await approval_task
        assert updated is not None
        assert updated.configuration["mcp"]["catalog_status"] == "needs_review"
        assert updated.configuration["execution_timeout"] == 45.0
        assert updated.configuration["require_approval"] is True
        assert updated.configuration["approval_timeout"] == 120
    finally:
        if approval_task is not None and not approval_task.done():
            approval_task.cancel()
            await asyncio.gather(approval_task, return_exceptions=True)
        await McpService.delete_server(server.id)


@pytest.mark.parametrize("size", [1, 60])
async def test_concurrent_bulk_catalog_import_has_constant_round_trips_and_no_agent_grants(processing_tenant, size):
    server = await McpService.create_server(
        name=f"bulk_{uuid.uuid4().hex[:12]}",
        display_name="Bulk catalog",
        endpoint_url="https://mcp.example.com/mcp",
        allowed_credential_scopes=("tenant",),
        default_credential_scope="tenant",
    )
    discovery = McpDiscoveryResult(
        "bulk",
        "1",
        "2025-11-25",
        [
            DiscoveredMcpTool(f"tool_{i}", f"Tool {i}", "Imported evidence", {"type": "object"}, None, "a" * 64)
            for i in range(size)
        ],
        "b" * 64,
    )
    db = await get_database()
    queries, commits = [], []

    def query(_connection, _cursor, statement, _parameters, _context, _executemany):
        queries.append(statement)

    def commit(_connection):
        commits.append(True)

    try:
        await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
        kwargs = {
            "server": server,
            "discovery": discovery,
            "created_by_user_id": canonical_test_user_id("svc|mcp-bulk", kind="service"),
            "credential_scope_policy": "tenant_required",
        }
        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", query)
        sa.event.listen(db.engine.sync_engine, "commit", commit)
        try:
            results = await asyncio.gather(
                McpService.import_catalog_tools(**kwargs), McpService.import_catalog_tools(**kwargs)
            )
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", query)
            sa.event.remove(db.engine.sync_engine, "commit", commit)
        assert sorted(map(len, results)) == [0, size]
        assert len(queries) == 9  # two fixed four-query admissions, one catalog INSERT
        assert len(commits) == 2
        assert sum("INSERT INTO tools" in statement for statement in queries) == 1
        assert sum("FROM mcp_servers" in statement and "FOR UPDATE" in statement for statement in queries) == 2
        rows = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert len(rows) == size
        assert all(row.tool.available and row.tool.archived_at is None for row in rows.values())
        assert all(row.tool.configuration["require_approval"] is True for row in rows.values())
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    sa.text("""
                SELECT count(*) FROM agent_tools a JOIN tools t ON t.id=a.tool_id
                WHERE t.source='mcp_server' AND t.configuration->'mcp'->>'server_id'=:id
            """),
                    {"id": server.id},
                )
                == 0
            )
    finally:
        await McpService.delete_server(server.id)


async def test_bulk_import_exposure_and_corrupt_saved_import_fail_before_any_new_rows(processing_tenant):
    from framework.extensions import register_catalog_exposure_policy
    from framework.extensions.contributions import extension_contribution_registry

    server = await McpService.create_server(
        name=f"policy_{uuid.uuid4().hex[:12]}",
        display_name="Catalog policy",
        endpoint_url="https://mcp.example.com/mcp",
        allowed_credential_scopes=("tenant",),
        default_credential_scope="tenant",
    )
    user = canonical_test_user_id("svc|mcp-policy", kind="service")
    discovery = McpDiscoveryResult(
        "policy",
        "1",
        "2025-11-25",
        [DiscoveredMcpTool(name, name, name, {"type": "object"}, None, "a" * 64) for name in ("hidden", "visible")],
        "b" * 64,
    )
    snapshot = extension_contribution_registry.snapshot()
    try:
        await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
        register_catalog_exposure_policy("test.bulk", hidden_tools={f"mcp_{server.name}_hidden"})
        kwargs = {
            "server": server,
            "discovery": discovery,
            "created_by_user_id": user,
            "credential_scope_policy": "tenant_required",
        }
        assert await McpService.import_catalog_tools(**kwargs) == [f"mcp_{server.name}_visible"]
        visible = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))["visible"]
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("""
                UPDATE tools SET configuration=jsonb_build_object('mcp', jsonb_build_object(
                    'server_id', CAST(:server AS text), 'remote_tool_name', 'visible')) WHERE id=CAST(:id AS uuid)
            """),
                {"server": server.id, "id": visible.tool.id},
            )
            await session.commit()
        extension_contribution_registry.restore(snapshot)
        with pytest.raises(McpServiceError, match="Missing configuration.mcp keys"):
            await McpService.import_catalog_tools(**kwargs)
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM tools WHERE name=:name"), {"name": f"mcp_{server.name}_hidden"}
                )
                == 0
            )
    finally:
        extension_contribution_registry.restore(snapshot)
        await McpService.delete_server(server.id)


async def test_bulk_import_unrelated_name_collision_is_loud_and_rolls_back_whole_catalog(processing_tenant):
    server = await McpService.create_server(
        name=f"collision_{uuid.uuid4().hex[:12]}",
        display_name="Catalog collision",
        endpoint_url="https://mcp.example.com/mcp",
        allowed_credential_scopes=("tenant",),
        default_credential_scope="tenant",
    )
    user = canonical_test_user_id("svc|mcp-collision", kind="service")
    discovery = McpDiscoveryResult(
        "collision",
        "1",
        "2025-11-25",
        [DiscoveredMcpTool(name, name, name, {"type": "object"}, None, "a" * 64) for name in ("alpha", "zeta")],
        "b" * 64,
    )
    collision = None
    try:
        await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
        collision = await ToolService.create_tool(
            user_id=user,
            name=f"mcp_{server.name}_zeta",
            description="Unrelated custom tool",
            function_code="export function example() { return true; }",
            export_name="example",
            args_schema={"type": "object"},
        )
        with pytest.raises(sa.exc.IntegrityError):
            await McpService.import_catalog_tools(
                server=server, discovery=discovery, created_by_user_id=user, credential_scope_policy="tenant_required"
            )
        assert await McpService.list_imported_tools(server.id) == []
        assert (await ToolService.get_tool(collision.id)).source == "custom"
    finally:
        await McpService.delete_server(server.id)
        if collision is not None:
            async with (await get_database()).async_session_factory() as session:
                await session.execute(sa.text("DELETE FROM tools WHERE id=CAST(:id AS uuid)"), {"id": collision.id})
                await session.commit()
