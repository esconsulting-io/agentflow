from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import event

from agentflow_core.database.catalog_locks import acquire_locks, tool_lock_key
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.mcp import imported_catalog, service as mcp_service_module
from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from agentflow_core.mcp.notifications import McpServiceError
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import index_imported_mcp_tools
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]

SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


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
            "catalog_status": catalog_status,
        },
    )


async def test_mcp_catalog_reconciliation_is_two_reads_one_lock_one_bulk_write_and_preserves_outer_keys() -> None:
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
    await McpService.update_server_catalog(server.id, discovery=initial, expected_server=server)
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
            await McpService.update_server_catalog(server.id, discovery=changed, expected_server=server)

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
    await McpService.update_server_catalog(server.id, discovery=initial, expected_server=server)
    await McpService.import_tool(
        server_id=server.id,
        remote_tool_name="alpha",
        created_by_user_id=canonical_test_user_id("svc|mcp-reconciliation", kind="service"),
    )
    changed = _discovery(("alpha", "c" * 64), ("beta", "b" * 64), catalog_digest="4" * 64)
    try:
        _catalog_result, imported_beta = await asyncio.gather(
            McpService.update_server_catalog(server.id, discovery=changed, expected_server=server),
            McpService.import_tool(
                server_id=server.id,
                remote_tool_name="beta",
                created_by_user_id=canonical_test_user_id("svc|mcp-reconciliation", kind="service"),
            ),
        )

        imported = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert set(imported) == {"alpha", "beta"}
        assert imported["alpha"].mcp.catalog_status == "active"
        assert imported["alpha"].mcp.tool_digest == "c" * 64
        assert imported["beta"].tool.id == imported_beta.id
        assert imported["beta"].mcp.catalog_status == "active"
        assert imported["beta"].mcp.tool_digest == "b" * 64
    finally:
        await McpService.delete_server(server.id)


@pytest.mark.parametrize("refresh_method", ["update_server_catalog", "merge_user_discovery_into_catalog"])
async def test_refresh_reloads_changed_schemas_and_reconciles_removed_tools_without_losing_user_choices(
    monkeypatch: pytest.MonkeyPatch, refresh_method: str
) -> None:
    """Protect refresh -> persisted catalog -> Tools page, including repeat refresh and re-add."""

    from agentflow_core.app.endpoints import tools as tools_endpoint
    from agentflow_core.database.connection import get_current_tenant
    from agentflow_core.database.migration_models import Agent, AgentTools
    from agentflow_core.tools.tool_service import tool_runtime_from_data
    from tests.fixtures.principals import authenticated_principal_fixture

    server = await _create_server(uuid.uuid4().hex[:12])
    agent_id = f"mcp-refresh-{uuid.uuid4().hex}"
    old_schema = {
        "type": "object",
        "properties": {"_confirm": {"type": "boolean"}},
        "required": ["_confirm"],
        "additionalProperties": False,
    }
    new_schema = {
        "type": "object",
        "properties": {"_count": {"type": "integer", "minimum": 1}},
        "required": ["_count"],
        "additionalProperties": False,
    }
    initial = _discovery(("_confirm", "a" * 64), ("retained", "b" * 64), catalog_digest="1" * 64)
    initial = replace(initial, tools=[replace(tool, input_schema=old_schema) for tool in initial.tools])
    db = await get_database()
    try:
        await McpService.update_server_catalog(server.id, discovery=initial, expected_server=server)
        for tool in initial.tools:
            await McpService.import_tool(
                server_id=server.id,
                remote_tool_name=tool.remote_tool_name,
                created_by_user_id=canonical_test_user_id("svc|mcp-reconciliation", kind="service"),
            )
        before = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        await ToolService.set_tool_available(before["_confirm"].tool.id, True)
        retained_id = before["retained"].tool.id
        await ToolService.update_tool(
            retained_id, configuration_patch={"display_name": "User label", "require_approval": True}
        )
        async with db.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
            await session.flush()
            session.add(
                AgentTools(
                    agent_id=agent_id,
                    tool_id=uuid.UUID(retained_id),
                    archived_at=datetime.now(UTC),
                    assignment_source="user",
                    config={"require_approval": False},
                )
            )
            await session.commit()
        before = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))

        changed = _discovery(("retained", "c" * 64), catalog_digest="2" * 64)
        changed = replace(changed, tools=[replace(changed.tools[0], input_schema=new_schema, output_schema=new_schema)])
        await getattr(McpService, refresh_method)(server.id, discovery=changed, expected_server=server)
        # Every service read opens another session, proving reconciliation is durable.
        after = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert set(after) == {"_confirm", "retained"}
        retained = after["retained"]
        assert retained.tool.id == retained_id
        assert retained.mcp.input_schema == new_schema
        assert retained.mcp.output_schema == new_schema
        assert retained.mcp.tool_digest == "c" * 64
        assert retained.mcp.catalog_status == "active"
        assert retained.configuration["require_approval"] is True
        assert retained.configuration["display_name"] == "User label"
        assert retained.tool.available is False
        async with db.async_session_factory() as session:
            assignment = (
                await session.execute(
                    sa.text(
                        "SELECT (archived_at IS NULL) AS is_active, config, assignment_source FROM "
                        "agent_tools WHERE agent_id = :id"
                    ),
                    {"id": agent_id},
                )
            ).one()
        assert assignment.is_active is False
        assert assignment.config == {"require_approval": False}
        assert assignment.assignment_source == "user"

        removed = after["_confirm"]
        assert removed.mcp.catalog_status == ("unavailable" if refresh_method == "update_server_catalog" else "active")
        catalog_rows = await tools_endpoint._load_summaries(
            authenticated_principal_fixture(
                user_id="dev|local-dev-user", tenant_name=get_current_tenant(), token_scopes=("agentflow:admin",)
            ),
            include_unavailable=True,
            tool_ids=[retained_id, removed.tool.id],
        )
        expected_ids = {retained_id}
        if refresh_method == "merge_user_discovery_into_catalog":
            expected_ids.add(removed.tool.id)
        assert {row.id for row in catalog_rows} == expected_ids
        runtime = tool_runtime_from_data(retained.tool)
        assert runtime.input_schema_openai == new_schema
        assert runtime.validate_parameters({"_count": 2}) == {"_count": 2}

        await getattr(McpService, refresh_method)(server.id, discovery=changed, expected_server=server)
        repeated = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert {name: tool.configuration for name, tool in repeated.items()} == {
            name: tool.configuration for name, tool in after.items()
        }
        assert {name: tool.tool.updated_at for name, tool in repeated.items()} == {
            name: tool.tool.updated_at for name, tool in after.items()
        }

        rediscovered = replace(changed, tools=[initial.tools[0], *changed.tools])
        await getattr(McpService, refresh_method)(server.id, discovery=rediscovered, expected_server=server)
        restored = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert restored["_confirm"].tool.id == before["_confirm"].tool.id
        assert restored["_confirm"].mcp.catalog_status == "active"
        assert restored["_confirm"].tool.available is True

        old_server_id = server.id
        await McpService.delete_server(old_server_id)
        assert await McpService.list_imported_tools(old_server_id) == []
        server = await McpService.create_server(
            name=server.name, display_name=server.display_name, endpoint_url=server.endpoint_url
        )
        await McpService.update_server_catalog(server.id, discovery=changed, expected_server=server)
        readded = await McpService.import_tool(
            server_id=server.id,
            remote_tool_name="retained",
            created_by_user_id=canonical_test_user_id("svc|mcp-reconciliation", kind="service"),
        )
        assert readded.id != retained_id
        assert [tool.name for tool in await McpService.list_imported_tools(server.id)] == [retained.tool.name]
    finally:
        await McpService.delete_server(server.id)
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()


@pytest.mark.parametrize("refresh_method", ["update_server_catalog", "merge_user_discovery_into_catalog"])
@pytest.mark.parametrize("tool_count", [1, 8])
async def test_catalog_refresh_repairs_missing_display_names_without_changing_tool_contracts(
    refresh_method: str, tool_count: int
) -> None:
    server = await _create_server(uuid.uuid4().hex[:12])
    refresh = getattr(McpService, refresh_method)
    initial = _discovery(*[(f"sales_{i}", "a" * 64) for i in range(tool_count)], catalog_digest="a" * 64)
    initial = replace(
        initial,
        tools=[replace(tool, title=None if i == 6 else f"Insights: Sales {i}") for i, tool in enumerate(initial.tools)],
    )
    try:
        await McpService.update_server_catalog(server.id, discovery=initial, expected_server=server)
        for tool in initial.tools:
            imported = await McpService.import_tool(
                server_id=server.id,
                remote_tool_name=tool.remote_tool_name,
                created_by_user_id=canonical_test_user_id("svc|mcp-reconciliation", kind="service"),
            )
            persisted = await ToolService.get_tool(imported.id)
            assert persisted is not None
            assert persisted.configuration["display_name"] == tool.title

        db = await get_database()
        before = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        async with db.async_session_factory() as session:
            for i, tool in enumerate(initial.tools):
                configuration = dict(before[tool.remote_tool_name].configuration)
                if i % 4 == 0:
                    configuration["display_name"] = None
                elif i % 4 == 1:
                    configuration["display_name"] = ""
                elif i % 4 == 2:
                    configuration.pop("display_name")
                else:
                    configuration["display_name"] = "My custom sales report"
                await session.execute(
                    sa.text("UPDATE tools SET configuration = :configuration WHERE id = :id").bindparams(
                        sa.bindparam("configuration", type_=sa.JSON)
                    ),
                    {"configuration": configuration, "id": before[tool.remote_tool_name].tool.id},
                )
            await session.commit()
        before = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        statements: list[str] = []

        def _record_statement(_conn, _cursor, statement, _parameters, _context, _executemany):  # noqa: ANN001
            statements.append(statement)

        assert db.engine is not None
        event.listen(db.engine.sync_engine, "before_cursor_execute", _record_statement)
        try:
            await refresh(server.id, discovery=initial, expected_server=server)
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", _record_statement)
        assert sum("SELECT id, name, configuration" in statement for statement in statements) == 1
        assert sum("pg_advisory_xact_lock" in statement for statement in statements) == 1
        assert sum("UPDATE tools AS tool" in statement for statement in statements) == 1
        assert len(statements) == 6
        after = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        titles = {tool.remote_tool_name: tool.title for tool in initial.tools}
        for remote_name, old in before.items():
            expected = dict(old.configuration)
            if not expected.get("display_name") and titles[remote_name] is not None:
                expected["display_name"] = titles[remote_name]
            assert after[remote_name].configuration == expected
            assert after[remote_name].tool.id == old.tool.id
            assert after[remote_name].tool.name == old.tool.name
            assert after[remote_name].tool.available == old.tool.available

        # An unassigned definition may adopt upstream metadata without overwriting administrator labels.
        changed_titles = replace(
            initial,
            tools=[replace(tool, title="Updated upstream title") if tool.title else tool for tool in initial.tools],
        )
        await refresh(server.id, discovery=changed_titles, expected_server=server)
        repeated = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        for observed in changed_titles.tools:
            name = observed.remote_tool_name
            expected = {
                **after[name].configuration,
                "mcp": {
                    **after[name].configuration["mcp"],
                    "approved_metadata": {"title": observed.title, "annotations": observed.annotations},
                },
            }
            assert repeated[name].configuration == expected
    finally:
        await McpService.delete_server(server.id)


@pytest.mark.parametrize(
    "refresh_method",
    ["update_server_catalog", "merge_user_discovery_into_catalog", "mark_imported_tools_catalog_status"],
)
@pytest.mark.parametrize("custom_name", [None, "My custom sales report"])
async def test_catalog_title_repair_preserves_concurrent_tool_edits(
    processing_tenant, monkeypatch: pytest.MonkeyPatch, refresh_method: str, custom_name: str | None
) -> None:
    server = await _create_server(uuid.uuid4().hex[:12])
    discovery = _discovery(("sales", "a" * 64), catalog_digest="a" * 64)
    refresh_task = None
    try:
        await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
        tool = await McpService.import_tool(
            server_id=server.id,
            remote_tool_name="sales",
            created_by_user_id=canonical_test_user_id("svc|mcp-reconciliation", kind="service"),
        )
        await ToolService.update_tool(tool.id, configuration_patch={"display_name": None, "require_approval": False})
        lock_requested = asyncio.Event()

        async def _observe_lock_request(session, keys):  # noqa: ANN001
            lock_requested.set()
            await acquire_locks(session, keys)

        monkeypatch.setattr(imported_catalog, "acquire_locks", _observe_lock_request)
        db = await get_database()
        async with asyncio.timeout(10):
            async with db.async_session_factory() as editor:
                await acquire_locks(editor, [tool_lock_key(tool.name)])
                refresh = getattr(McpService, refresh_method)
                refresh_kwargs = (
                    {"catalog_status": "needs_review"}
                    if refresh_method == "mark_imported_tools_catalog_status"
                    else {"discovery": discovery, "expected_server": server}
                )
                refresh_task = asyncio.create_task(refresh(server.id, **refresh_kwargs))
                await lock_requested.wait()
                # Discovery has read the old row and is waiting for this editor's lock.
                await ToolService.update_tool(
                    tool.id,
                    configuration_patch={
                        "display_name": custom_name,
                        "require_approval": True,
                        "execution_timeout": 45.0,
                    },
                    session=editor,
                )
                await editor.commit()
            await refresh_task
        persisted = await ToolService.get_tool(tool.id)
        assert persisted is not None
        invalidation = refresh_method == "mark_imported_tools_catalog_status"
        assert persisted.configuration["display_name"] == (custom_name if invalidation else custom_name or "Sales")
        assert persisted.configuration["require_approval"] is True
        assert persisted.configuration["execution_timeout"] == 45.0
        assert persisted.configuration["mcp"]["tool_digest"] == "a" * 64
        assert persisted.configuration["mcp"]["catalog_status"] == ("needs_review" if invalidation else "active")
    finally:
        if refresh_task is not None and not refresh_task.done():
            refresh_task.cancel()
            await asyncio.gather(refresh_task, return_exceptions=True)
        await McpService.delete_server(server.id)


async def test_background_access_refresh_preserves_authority_without_remote_io_at_turn_start(
    processing_tenant, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import ANY, AsyncMock

    from agentflow_core.agents.agent import Agent as RuntimeAgent
    from agentflow_core.catalog.agent_tool_assignment_service import (
        AgentToolAuthorityError,
        get_active_agent_tool_assignments,
        require_active_agent_tools,
    )
    from agentflow_core.context.tool_context import clear_context
    from agentflow_core.database.migration_models import Agent, AgentTools, ToolModel
    from agentflow_core.integrations.mcp_projection_refresh import refresh_projection_candidates
    from agentflow_core.mcp_contract import parse_mcp_tool_configuration
    from agentflow_core.models.executable import ExecutionContext
    from agentflow_core.tools.mcp_runtime import McpTool
    from agentflow_core.tools.runtime_context import build_tool_runtime_context
    from agentflow_core.utils.encryption import get_encryption_service
    from tests.fixtures.principals import set_full_context_fixture

    monkeypatch.setenv("ENCRYPTION_KEY", "12" * 32)
    get_encryption_service.cache_clear()
    suffix = uuid.uuid4().hex[:12]
    agent_id = f"title-repair-{suffix}"
    user_id = canonical_test_user_id(f"oauth-title-{suffix}")
    server = await McpService.create_server(
        name=f"oauth_title_{suffix}",
        display_name="OAuth title repair",
        endpoint_url=f"https://title-{suffix}.example.com/mcp",
        auth_type="oauth",
    )
    db = await get_database()
    try:
        discovery = _discovery(("sales", "a" * 64), catalog_digest="b" * 64)
        discovery = replace(discovery, tools=[replace(discovery.tools[0], title="Insights: Sales")])
        await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
        imported = await McpService.import_tool(
            server_id=server.id,
            remote_tool_name="sales",
            created_by_user_id=user_id,
        )
        await ToolService.set_tool_available(imported.id, True)
        await ToolService.update_tool(
            imported.id, configuration_patch={"display_name": None, "require_approval": False}
        )
        credential = await McpService.upsert_credential(
            server_id=server.id,
            credential_scope="user",
            user_id=user_id,
            auth_type="oauth",
            payload={
                "tokens": {"access_token": "fixture-token", "token_type": "Bearer"},
                "client_info": {"redirect_uris": ["https://client.test/callback"], "client_id": "fixture"},
                "authorization_server": "https://auth.test/",
                "resource": server.endpoint_url,
            },
        )
        async with db.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
            await session.flush()
            session.add(AgentTools(agent_id=agent_id, tool_id=uuid.UUID(imported.id), config={}))
            await session.commit()
        snapshot = (await get_active_agent_tool_assignments(db, [agent_id]))[agent_id]
        assert snapshot.tool_names == (imported.name,)
        expected = dict(snapshot.tool_fingerprints)
        before = await ToolService.get_tool(imported.id)
        client = SimpleNamespace(call_tool=AsyncMock(return_value={"content": [], "isError": False}))
        tool = McpTool(
            name=imported.name,
            description=imported.description,
            mcp_config=parse_mcp_tool_configuration(before.configuration),
            require_approval=False,
            client=client,
        )
        monkeypatch.setattr(McpService, "discover_url", AsyncMock(return_value=discovery))
        set_full_context_fixture("fixture-bearer", tenant_id=processing_tenant, user_id=user_id, agent_id=agent_id)
        agent = object.__new__(RuntimeAgent)
        agent.tool_manager = SimpleNamespace(get_tool=lambda _name: tool, resolve_tool_name=lambda name: name)
        visible = await agent._resolve_user_visible_mcp_tool_names(
            [{"type": "function", "function": {"name": tool.name}}], user_id=user_id
        )
        assert visible == set()
        McpService.discover_url.assert_not_awaited()
        assert (
            await refresh_projection_candidates(
                credentials=[credential], tenant_id=processing_tenant, concurrency=1, reason="background"
            )
            == 1
        )
        visible = await agent._resolve_user_visible_mcp_tool_names(
            [{"type": "function", "function": {"name": tool.name}}], user_id=user_id
        )
        assert visible == {tool.name}
        repaired = await ToolService.get_tool(imported.id)
        assert repaired.configuration == {**before.configuration, "display_name": "Insights: Sales"}
        assert repaired.updated_at > before.updated_at
        # Exercise the same canonical recheck used by dispatch, with the pre-refresh snapshot.
        await require_active_agent_tools(db, agent_id, [tool.name], expected)
        result_stream = await tool._execute_with_retry(
            {},
            ExecutionContext(call_id=suffix, tenant_id=processing_tenant),
            runtime=build_tool_runtime_context(call_id=suffix, tenant_id=processing_tenant, user_id=user_id),
            call_timeout=tool.timeout,
        )
        result = await result_stream
        assert result == {
            "type": "mcp_tool_result",
            "result": {"content": [], "isError": False},
            "content_trust": "untrusted_external",
        }
        client.call_tool.assert_awaited_once_with(
            server.endpoint_url,
            remote_tool_name="sales",
            arguments={},
            approved_input_schema=tool.mcp_config.input_schema,
            headers={"Authorization": "Bearer fixture-token"},
            progress_callback=ANY,
        )
        assert callable(client.call_tool.await_args.kwargs["progress_callback"])
        assert not await McpService.user_can_access_tool(
            tool,
            user_id=canonical_test_user_id(f"other-{suffix}"),
            credential_grant_id=credential.oauth_grant_id,
        )
        # Contract columns must invalidate the snapshot even without a timestamp bump.
        for changed_contract in (
            {"description": "Different callable instructions"},
            {"source": "custom"},
            {"function_code": "return 'changed'"},
            {"created_by_user_id": canonical_test_user_id(f"owner-{suffix}")},
        ):
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.update(ToolModel)
                    .where(ToolModel.id == uuid.UUID(imported.id))
                    .values(**changed_contract, updated_at=before.updated_at)
                )
                with pytest.raises(AgentToolAuthorityError, match=tool.name):
                    await require_active_agent_tools(db, agent_id, [tool.name], expected, session=session)
                await session.rollback()
        await ToolService.update_tool(imported.id, configuration_patch={"require_approval": True})
        with pytest.raises(AgentToolAuthorityError, match=tool.name):
            await require_active_agent_tools(db, agent_id, [tool.name], expected)
    finally:
        clear_context()
        async with tenant_context(processing_tenant):
            async with db.async_session_factory() as session:
                await session.execute(sa.delete(AgentTools).where(AgentTools.agent_id == agent_id))
                await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
                await session.commit()
            await McpService.delete_server(server.id)
        get_encryption_service.cache_clear()


@pytest.mark.parametrize("refresh_method", ["update_server_catalog", "merge_user_discovery_into_catalog"])
async def test_assigned_definition_change_stays_unapproved_until_exact_digest_is_reviewed(
    refresh_method, processing_tenant, monkeypatch
):
    from dataclasses import replace

    suffix = uuid.uuid4().hex[:12]
    server = await _create_server(suffix)
    initial = _discovery(("changed", "a" * 64), ("unchanged", "b" * 64), catalog_digest="1" * 64)
    initial = replace(
        initial, tools=[replace(t, title="Initial title", annotations={"readOnlyHint": True}) for t in initial.tools]
    )
    await McpService.update_server_catalog(server.id, discovery=initial, expected_server=server)
    await McpService.import_catalog_tools(
        server=server,
        created_by_user_id=canonical_test_user_id("svc|mcp-reconciliation", kind="service"),
    )
    originals = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
    changed, sibling = originals["changed"].tool, originals["unchanged"].tool
    db = await get_database()
    agent_id = str(uuid.uuid4())
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("INSERT INTO agents(id,name,is_system_agent,archived_at) VALUES(:id,:name,false,NULL)"),
            {"id": agent_id, "name": f"Review{suffix}"},
        )
        await session.execute(
            sa.text(
                "INSERT INTO agent_tools(agent_id,tool_id,archived_at,assignment_source) "
                "VALUES(:agent,:tool,NULL,'user')"
            ),
            {"agent": agent_id, "tool": changed.id},
        )
        await session.commit()
    try:
        updated = _discovery(("changed", "c" * 64), ("unchanged", "b" * 64), catalog_digest="2" * 64)
        updated = replace(
            updated,
            tools=[
                replace(t, title="Approved title", annotations={"readOnlyHint": False})
                if t.remote_tool_name == "changed"
                else t
                for t in updated.tools
            ],
        )
        await getattr(McpService, refresh_method)(server.id, discovery=updated, expected_server=server)
        imported = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert imported["changed"].mcp.catalog_status == "needs_review"
        assert imported["changed"].mcp.tool_digest == "a" * 64
        assert imported["unchanged"].mcp.catalog_status == "active"
        assert imported["unchanged"].tool.id == sibling.id
        reviews = await McpService.list_catalog_reviews(server.id)
        assert reviews[0]["approved"]["tool_digest"] == "a" * 64
        assert reviews[0]["proposed"]["tool_digest"] == "c" * 64
        assert reviews[0]["approved"]["title"] == "Initial title"
        assert reviews[0]["approved"]["annotations"] == {"readOnlyHint": True}
        assert reviews[0]["approved"]["metadata_known"] is True
        # Repeated discovery cannot silently approve a waiting definition.
        await getattr(McpService, refresh_method)(server.id, discovery=updated, expected_server=server)
        from fastapi import FastAPI
        import httpx

        from agentflow_core.app.api_errors import ApiError, api_error_handler
        from agentflow_core.app.endpoints.mcp_catalog_review import router
        from agentflow_core.app.middleware.auth import get_current_user
        from tests.fixtures.principals import authenticated_principal_fixture

        principal = authenticated_principal_fixture(
            user_id=f"review-admin-{suffix}",
            tenant_name=processing_tenant,
            principal_type="machine",
            token_scopes=["agentflow:admin", "tools:write"],
        )
        app = FastAPI()
        app.add_exception_handler(ApiError, api_error_handler)
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: principal
        rejected_audits = []

        async def unavailable(*args, **kwargs):
            rejected_audits.append(kwargs["action"])
            raise RuntimeError("Audit store unavailable")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            path = f"/mcp-servers/{server.id}/catalog-reviews/{changed.id}/approve"
            stale = await client.post(path, json={"expected_digest": "b" * 64})
            assert stale.status_code == 409 and stale.json()["code"] == "mcp_catalog_review_conflict"
            with monkeypatch.context() as scoped:
                scoped.setattr(mcp_service_module, "record_catalog_mutation", unavailable)
                failed = await client.post(path, json={"expected_digest": "c" * 64})
            assert failed.status_code == 500, failed.text
            assert rejected_audits == ["mcp_tool.catalog_approve"]
            unchanged = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))["changed"]
            assert unchanged.mcp.catalog_status == "needs_review" and unchanged.mcp.tool_digest == "a" * 64
            response = await client.post(path, json={"expected_digest": "c" * 64})
            assert response.status_code == 204, response.text
        async with db.async_session_factory() as session:
            audit = (
                await session.execute(
                    sa.text(
                        'SELECT actor_user_id, tenant_name, "before", "after" FROM admin_audit_events '
                        "WHERE resource_id=:id AND action='mcp_tool.catalog_approve'"
                    ),
                    {"id": str(changed.id)},
                )
            ).one()
        assert audit.actor_user_id == principal.user_id and audit.tenant_name == processing_tenant
        assert set(audit.before) == set(audit.after) == {"name", "definition_sha256"}
        assert audit.before["definition_sha256"] != audit.after["definition_sha256"]

        approved = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))["changed"]
        assert approved.mcp.catalog_status == "active"
        assert approved.mcp.tool_digest == "c" * 64
        assert approved.tool.description == "Tool changed"
        later = replace(
            updated,
            tools=[
                replace(t, digest="d" * 64, title="Later title", annotations={"destructiveHint": True})
                if t.remote_tool_name == "changed"
                else t
                for t in updated.tools
            ],
        )
        await getattr(McpService, refresh_method)(server.id, discovery=later, expected_server=server)
        [review] = await McpService.list_catalog_reviews(server.id)
        assert review["approved"]["title"] == "Approved title"
        assert review["approved"]["annotations"] == {"readOnlyHint": False}
        assert review["proposed"]["annotations"] == {"destructiveHint": True}
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()
        await McpService.delete_server(server.id)


async def test_legacy_approved_catalog_upgrades_unchanged_hash_but_requires_review_for_changed_annotations():
    import hashlib
    import json

    from agentflow_core.mcp_contract import tool_digest

    suffix = uuid.uuid4().hex[:12]
    server = await _create_server(suffix)
    initial = _discovery(("unchanged", "a" * 64), ("changed", "b" * 64), catalog_digest="1" * 64)
    initial_tools = []
    for tool in initial.tools:
        payload = {
            "description": tool.description,
            "input_schema": tool.input_schema,
            "output_schema": tool.output_schema,
            "remote_tool_name": tool.remote_tool_name,
        }
        legacy = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
        ).hexdigest()
        initial_tools.append(replace(tool, digest=legacy, annotations={"readOnlyHint": True}))
    initial = replace(initial, tools=initial_tools)
    await McpService.update_server_catalog(server.id, discovery=initial, expected_server=server)
    db = await get_database()
    agent_id = str(uuid.uuid4())
    try:
        for tool in initial.tools:
            imported = await McpService.import_tool(
                server_id=server.id,
                remote_tool_name=tool.remote_tool_name,
                created_by_user_id=canonical_test_user_id("legacy-review"),
            )
            async with db.async_session_factory() as session:
                if tool.remote_tool_name == "unchanged":
                    await session.execute(
                        sa.text("INSERT INTO agents(id,name,is_system_agent,archived_at) VALUES(:id,:name,false,NULL)"),
                        {"id": agent_id, "name": f"Legacy{suffix}"},
                    )
                await session.execute(
                    sa.text(
                        "INSERT INTO agent_tools(agent_id,tool_id,archived_at,assignment_source) "
                        "VALUES(:agent,:tool,NULL,'user')"
                    ),
                    {"agent": agent_id, "tool": imported.id},
                )
                await session.commit()
        incoming = []
        for tool in initial.tools:
            annotations = tool.annotations if tool.remote_tool_name == "unchanged" else {"readOnlyHint": False}
            incoming.append(
                replace(
                    tool,
                    annotations=annotations,
                    digest=tool_digest(
                        remote_tool_name=tool.remote_tool_name,
                        description=tool.description,
                        input_schema=tool.input_schema,
                        output_schema=tool.output_schema,
                        title=tool.title,
                        annotations=annotations,
                    ),
                )
            )
        await McpService.update_server_catalog(
            server.id, discovery=replace(initial, tools=incoming, catalog_digest="2" * 64), expected_server=server
        )
        imported = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
        assert imported["unchanged"].mcp.catalog_status == "active"
        assert imported["unchanged"].mcp.tool_digest == incoming[0].digest
        assert imported["changed"].mcp.catalog_status == "needs_review"
        assert imported["changed"].mcp.tool_digest == initial.tools[1].digest
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()
        await McpService.delete_server(server.id)
