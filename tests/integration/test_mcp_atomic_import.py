"""Real PostgreSQL rollback and administrator-choice protection during auto-import."""

from unittest.mock import AsyncMock
import uuid

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from framework.mcp.models import index_imported_mcp_tools
from framework.mcp.service import McpService
from framework.services.tool_service import ToolService
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


async def test_auto_import_rolls_back_failed_insert_and_retries_active_without_enabling_existing_tools(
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
            for name, digest in [("disabled", "a"), ("new", "b")]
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
        insert = ToolService._insert_tool_row
        failed_once = False

        async def fail_after_insert(session, tool):
            nonlocal failed_once
            await insert(session, tool)
            if not failed_once:
                failed_once = True
                raise RuntimeError("failure after SQL insertion before commit")

        monkeypatch.setattr(ToolService, "_insert_tool_row", fail_after_insert)
        activate = AsyncMock(side_effect=AssertionError("auto-import must insert active atomically"))
        monkeypatch.setattr(ToolService, "set_tool_active", activate)
        kwargs = {
            "server": server,
            "discovery": discovery,
            "created_by_user_id": user_id,
            "credential_scope_policy": "tenant_required",
        }
        with pytest.raises(RuntimeError, match="failure after SQL insertion before commit"):
            await McpService.import_catalog_tools(**kwargs)
        rows = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert set(rows) == {"disabled"}
        assert rows["disabled"].tool.id == disabled.id
        assert rows["disabled"].tool.is_active is False
        assert await McpService.import_catalog_tools(**kwargs) == [f"mcp_{server.name}_new"]
        rows = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert set(rows) == {"disabled", "new"}
        assert rows["disabled"].tool.is_active is False
        assert rows["new"].tool.is_active is True
        assert "inactive_reason" not in rows["new"].tool.metadata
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


async def test_import_refresh_same_tool_uses_current_catalog_after_concurrent_refresh(
    processing_tenant, monkeypatch: pytest.MonkeyPatch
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
    get_server = McpService.get_server

    async def observed_get_server(*args, **kwargs):
        result = await get_server(*args, **kwargs)
        catalog_read.set()
        return result

    async def paused_create(**kwargs):
        await resume_import.wait()
        return await create(**kwargs)

    task = None
    try:
        await McpService.update_server_catalog(server.id, discovery=discovery("a"), expected_server=server)
        monkeypatch.setattr(ToolService, "create_mcp_tool", paused_create)
        monkeypatch.setattr(McpService, "get_server", observed_get_server)
        db = await get_database()
        async with db.async_session_factory() as owner:
            await owner.execute(sa.text("SELECT id FROM mcp_servers WHERE id = :id FOR UPDATE"), {"id": server.id})
            task = asyncio.create_task(
                McpService.import_tool(
                    server_id=server.id,
                    remote_tool_name="alpha",
                    created_by_user_id=canonical_test_user_id("svc|mcp-race", kind="service"),
                    credential_scope_policy="tenant_required",
                )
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
