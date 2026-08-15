from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import event

from framework.database.connection import get_database, set_current_tenant
from framework.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from framework.mcp.models import index_imported_mcp_tools
from framework.mcp.service import McpService, McpServiceError
from framework.services.tool_service import ToolService
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "syncly")
SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


def _discovery(*tools: tuple[str, str], catalog_digest: str) -> McpDiscoveryResult:
    return McpDiscoveryResult(
        server_name="catalog-reconciliation",
        server_version="1.0.0",
        protocol_version="2025-11-25",
        tools=[
            DiscoveredMcpTool(
                remote_tool_name=remote_name,
                title=remote_name.title(),
                description=f"Tool {remote_name}",
                input_schema=SCHEMA,
                output_schema=None,
                digest=tool_digest,
            )
            for remote_name, tool_digest in tools
        ],
        catalog_digest=catalog_digest,
    )


async def _create_server(suffix: str):
    return await McpService.create_server(
        name=f"reconcile_{suffix}",
        display_name=f"Reconcile {suffix}",
        endpoint_url=f"https://reconcile-{suffix}.example.com/mcp",
        allowed_credential_scopes=("tenant",),
        default_credential_scope="tenant",
    )


async def _create_imported_tool(
    *,
    server_id: str,
    server_name: str,
    remote_tool_name: str,
    tool_digest: str,
    catalog_status: str = "active",
):
    return await ToolService.create_mcp_tool(
        user_id=canonical_test_user_id("svc|mcp-reconciliation", kind="service"),
        name=f"mcp_{server_name}_{remote_tool_name}",
        description=f"Imported {remote_tool_name}",
        display_name=f"Display {remote_tool_name}",
        execution_timeout=17.5,
        require_approval=False,
        tags=["mcp", remote_tool_name],
        mcp_config={
            "server_id": server_id,
            "remote_tool_name": remote_tool_name,
            "input_schema": SCHEMA,
            "output_schema": None,
            "tool_digest": tool_digest,
            "credential_scope_policy": "tenant_required",
            "catalog_status": catalog_status,
        },
    )


async def test_mcp_catalog_reconciliation_is_one_read_one_lock_one_bulk_write_and_preserves_outer_keys() -> None:
    suffix = uuid.uuid4().hex[:12]
    server = await _create_server(suffix)
    try:
        for index in range(8):
            await _create_imported_tool(
                server_id=server.id,
                server_name=server.name,
                remote_tool_name=f"tool_{index}",
                tool_digest="a" * 64,
            )
        before = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        before_outer = {
            remote_name: {key: value for key, value in imported.configuration.items() if key != "mcp"}
            for remote_name, imported in before.items()
        }

        db = await get_database()
        assert db.engine is not None
        statements: list[str] = []

        def _record_statement(_conn, _cursor, statement, _parameters, _context, _executemany):  # noqa: ANN001
            if "tools" in statement or "pg_advisory_xact_lock" in statement:
                statements.append(statement)

        event.listen(db.engine.sync_engine, "before_cursor_execute", _record_statement)
        try:
            await McpService.mark_imported_tools_catalog_status(server.id, catalog_status="needs_review")
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", _record_statement)

        assert sum("SELECT id, name, configuration" in statement for statement in statements) == 1
        assert sum("pg_advisory_xact_lock" in statement for statement in statements) == 1
        assert sum("UPDATE tools AS tool" in statement for statement in statements) == 1
        assert sum("UPDATE tools\n" in statement for statement in statements) == 0

        after = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert {imported.mcp.catalog_status for imported in after.values()} == {"needs_review"}
        assert {
            remote_name: {key: value for key, value in imported.configuration.items() if key != "mcp"}
            for remote_name, imported in after.items()
        } == before_outer
    finally:
        await McpService.delete_server(server.id)


async def test_mcp_catalog_discovery_rolls_back_server_and_tool_changes_when_any_stored_row_is_malformed() -> None:
    suffix = uuid.uuid4().hex[:12]
    server = await _create_server(suffix)
    initial = _discovery(("valid", "a" * 64), ("malformed", "a" * 64), catalog_digest="1" * 64)
    await McpService.update_server_catalog(server.id, discovery=initial)
    valid = await _create_imported_tool(
        server_id=server.id,
        server_name=server.name,
        remote_tool_name="valid",
        tool_digest="a" * 64,
    )
    malformed = await _create_imported_tool(
        server_id=server.id,
        server_name=server.name,
        remote_tool_name="malformed",
        tool_digest="a" * 64,
    )
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("""
                    UPDATE tools
                    SET configuration = configuration #- '{mcp,tool_digest}'
                    WHERE id = :tool_id
                """),
                {"tool_id": malformed.id},
            )
            await session.commit()

        changed = _discovery(("valid", "b" * 64), ("malformed", "b" * 64), catalog_digest="2" * 64)
        with pytest.raises(McpServiceError, match="Missing configuration.mcp keys.*tool_digest"):
            await McpService.update_server_catalog(server.id, discovery=changed)

        persisted_server = await McpService.get_server(server.id)
        persisted_valid = await ToolService.get_tool(valid.id)
        assert persisted_server is not None
        assert persisted_server.catalog_digest == initial.catalog_digest
        assert persisted_server.last_catalog == initial.catalog_payload()
        assert persisted_valid is not None
        assert persisted_valid.configuration["mcp"]["catalog_status"] == "active"
        assert persisted_valid.configuration["mcp"]["tool_digest"] == "a" * 64
    finally:
        await McpService.delete_server(server.id)


async def test_concurrent_mcp_import_and_catalog_discovery_preserve_import_and_status_semantics() -> None:
    suffix = uuid.uuid4().hex[:12]
    server = await _create_server(suffix)
    initial = _discovery(("alpha", "a" * 64), ("beta", "b" * 64), catalog_digest="3" * 64)
    await McpService.update_server_catalog(server.id, discovery=initial)
    await McpService.import_tool(
        server_id=server.id,
        remote_tool_name="alpha",
        created_by_user_id=canonical_test_user_id("svc|mcp-reconciliation", kind="service"),
        credential_scope_policy="tenant_required",
    )
    changed = _discovery(("alpha", "c" * 64), ("beta", "b" * 64), catalog_digest="4" * 64)
    try:
        _catalog_result, imported_beta = await asyncio.gather(
            McpService.update_server_catalog(server.id, discovery=changed),
            McpService.import_tool(
                server_id=server.id,
                remote_tool_name="beta",
                created_by_user_id=canonical_test_user_id("svc|mcp-reconciliation", kind="service"),
                credential_scope_policy="tenant_required",
            ),
        )

        imported = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert set(imported) == {"alpha", "beta"}
        assert imported["alpha"].mcp.catalog_status == "needs_review"
        assert imported["alpha"].mcp.tool_digest == "a" * 64
        assert imported["beta"].tool.id == imported_beta.id
        assert imported["beta"].mcp.catalog_status == "active"
        assert imported["beta"].mcp.tool_digest == "b" * 64
    finally:
        await McpService.delete_server(server.id)
