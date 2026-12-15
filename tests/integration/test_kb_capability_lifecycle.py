"""PostgreSQL-backed KB capability ownership and runtime-authority tests."""

from __future__ import annotations

import importlib
import os
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import text

from app.endpoints.manifests import tools as manifest_tools
from framework.agent_tool_requirements import (
    REQUIREMENT_CONFIG_KEY,
    USER_DISABLED_CONFIG_KEY,
    sync_agent_tool_requirements,
)
from framework.agents.configuration_service import AgentConfigurationService
from framework.bootstrap.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_tools import tenant_tools
from framework.catalog.agent_tool_assignment_service import (
    AgentToolAuthorityError,
    get_active_agent_tool_assignments,
    require_active_agent_tools,
)
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.catalog_authoring.content_catalog_store import ContentCatalogStore
from framework.database.agent_assignment_store import AgentAssignmentStore
from framework.database.connection import close_database, get_database
from framework.models.agent_models import AgentConfig
from framework.tool_catalog import KB_CAPABILITY_TOOL_NAMES
from tests.fixtures.agent_assignments import update_agent_configuration

pytestmark = [
    pytest.mark.integration,
]

TENANT = os.getenv("TENANT", "contoso")


async def _create_lifecycle_agent(db):
    kb_id, tool_ids = await _create_lifecycle_kb_and_load_tools(db)
    retrieval_id = tool_ids["retrieval"]

    agent_id = f"kb-capability-test-{uuid.uuid4().hex}"
    agent_name = f"KB Capability Test {uuid.uuid4().hex}"
    await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=agent_id,
            name=agent_name,
            description="temporary integration-test agent",
            created_by_user_id="kb-capability-integration-test",
            is_system_agent=False,
        )
    )

    return SimpleNamespace(
        agent_id=agent_id,
        agent_name=agent_name,
        kb_id=kb_id,
        retrieval_id=retrieval_id,
        tool_ids=tool_ids,
    )


async def _insert_decorator_default(db, state) -> None:
    """Insert an unmarked system default after registry bootstrap has run."""
    async with db.async_session_factory() as session:
        await session.execute(
            text("""
                INSERT INTO agent_tools (agent_id, tool_id, config, archived_at, assignment_source)
                VALUES (:agent_id, CAST(:tool_id AS uuid), '{"decorator":"default"}'::jsonb, NULL, 'system_default')
                ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                    config = EXCLUDED.config,
                    archived_at = NULL,
                    assignment_source = 'system_default'
            """),
            {"agent_id": state.agent_id, "tool_id": state.retrieval_id},
        )
        await session.commit()


async def _create_lifecycle_kb_and_load_tools(db):
    kb_id = str(uuid.uuid4())
    async with db.async_session_factory() as session:
        await session.execute(
            text("""
                INSERT INTO knowledge_bases (id, name, description, config, published_at)
                VALUES (CAST(:kb_id AS uuid), :name, 'KB capability lifecycle fixture', '{}'::jsonb, now())
            """),
            {"kb_id": kb_id, "name": f"kb-capability-{uuid.uuid4().hex}"},
        )
        tool_rows = (
            await session.execute(
                text("""
                    SELECT name, id::text AS id
                    FROM tools
                    WHERE available = true AND archived_at IS NULL AND name = ANY(:tool_names)
                """),
                {"tool_names": list(KB_CAPABILITY_TOOL_NAMES)},
            )
        ).fetchall()
        await session.commit()
    tool_names = {row.name for row in tool_rows}
    assert tool_names == set(KB_CAPABILITY_TOOL_NAMES), (
        f"Tenant bootstrap must seed KB capability tools; found {sorted(tool_names)}"
    )
    return kb_id, {str(row.name): str(row.id) for row in tool_rows}


async def _delete_lifecycle_agent(db, agent_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
        await session.commit()


async def _delete_lifecycle_state(db, *, agent_id: str, kb_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
        await session.execute(
            text("DELETE FROM knowledge_bases WHERE id = CAST(:kb_id AS uuid)"),
            {"kb_id": kb_id},
        )
        await session.commit()


@pytest.fixture(autouse=True)
async def _fresh_db_with_kb_tools(requires_database):
    await close_database()
    for module in (
        "tools.internal.retrieval",
        "framework.first_party.builtins.attachment_reads",
        "tools.knowledge.read_kb_document",
        "tools.attachments.view_file",
    ):
        importlib.import_module(module)
    await tenant_tools.ensure_system_tools_synced_to_db(await get_database())
    yield
    await close_database()


# An independently selected search keeps its document reader; view_file is granted only by an available KB.
INDEPENDENT_SEARCH_TOOL_NAMES = {"retrieval", "read_kb_document"}


@pytest.fixture
async def lifecycle_state():
    db = await get_database()
    state = await _create_lifecycle_agent(db)
    try:
        yield db, state
    finally:
        await _delete_lifecycle_state(db, agent_id=state.agent_id, kb_id=state.kb_id)


async def _assignment_rows(db, agent_id: str):
    async with db.async_session_factory() as session:
        return (
            await session.execute(
                text("""
                    SELECT t.name, (at.archived_at IS NULL) AS is_active, at.assignment_source, at.config
                    FROM agent_tools at
                    JOIN tools t ON t.id = at.tool_id
                    WHERE at.agent_id = :agent_id AND t.name = ANY(:tool_names)
                    ORDER BY t.name
                """),
                {"agent_id": agent_id, "tool_names": list(KB_CAPABILITY_TOOL_NAMES)},
            )
        ).fetchall()


@pytest.mark.parametrize("independent_search", [False, True])
@pytest.mark.parametrize("inactive", [False, True], ids=["active-owner", "inactive-owner"])
async def test_kb_pause_restores_implicit_tools_without_changing_saved_owners(
    lifecycle_state, independent_search, inactive
):
    db, state = lifecycle_state
    if independent_search:
        await AgentCatalogStore(db).assign_tool_to_agent(state.agent_id, state.retrieval_id)
    await AgentCatalogStore(db).assign_knowledge_base(state.agent_id, state.kb_id)
    for available in (False, False, True):
        if inactive:
            await AgentCatalogStore(db).update_agent(state.agent_id, {"is_active": False})
        result = await ContentCatalogStore(db).set_db_knowledge_base_available(state.kb_id, available)
        assert result["available"] is available
        if inactive:
            await AgentCatalogStore(db).update_agent(state.agent_id, {"is_active": True})
        await require_active_agent_tools(db, state.agent_id, ["get_cached_result"])
        assert await AgentAssignmentStore(db).get_knowledge_bases(state.agent_id) == [state.kb_id]
        rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
        if available or independent_search:
            expected = set(KB_CAPABILITY_TOOL_NAMES) if available else INDEPENDENT_SEARCH_TOOL_NAMES
            assert set(rows) == expected
            assert all(row.is_active for row in rows.values())
            await require_active_agent_tools(db, state.agent_id, sorted(expected))
            if independent_search:
                assert rows["retrieval"].assignment_source == "user"
        else:
            assert rows == {}
            with pytest.raises(AgentToolAuthorityError, match="retrieval"):
                await require_active_agent_tools(db, state.agent_id, ["retrieval"])


async def test_kb_enablement_rolls_back_when_required_reader_is_disabled(lifecycle_state):
    from framework.agent_tool_requirements import RequiredToolError

    db, state = lifecycle_state
    await AgentCatalogStore(db).assign_knowledge_base(state.agent_id, state.kb_id)
    await ContentCatalogStore(db).set_db_knowledge_base_available(state.kb_id, False)
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE tools SET available = false WHERE name = 'read_kb_document'"))
        await session.commit()
    try:
        with pytest.raises(RequiredToolError, match="Required tools are missing or unavailable: read_kb_document"):
            await ContentCatalogStore(db).set_db_knowledge_base_available(state.kb_id, True)
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT available FROM knowledge_bases WHERE id = CAST(:id AS uuid)"), {"id": state.kb_id}
                )
                is False
            )
        assert await _assignment_rows(db, state.agent_id) == []
        assert await AgentAssignmentStore(db).get_knowledge_bases(state.agent_id) == [state.kb_id]
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET available = true WHERE name = 'read_kb_document'"))
            await session.commit()


@pytest.mark.parametrize("independent_search", [False, True])
@pytest.mark.parametrize("inactive", [False, True], ids=["active-owner", "inactive-owner"])
async def test_kb_deletion_revokes_implicit_tools_and_only_its_binding_snapshots(
    lifecycle_state, monkeypatch, independent_search, inactive
):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    from framework.execution.runtime_sessions import issue_runtime_snapshot_in_session
    from framework.knowledge_bases.kb_lifecycle import delete_kb_resources_by_identity

    db, state = lifecycle_state
    if independent_search:
        await AgentCatalogStore(db).assign_tool_to_agent(state.agent_id, state.retrieval_id)
    await AgentCatalogStore(db).assign_knowledge_base(state.agent_id, state.kb_id)
    principal_key = uuid.uuid4().hex
    snapshots = []
    scopes = [uuid.uuid4().hex, uuid.uuid4().hex]
    other_id = str(uuid.uuid4())
    try:
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE knowledge_bases SET name = :name WHERE id = CAST(:id AS uuid)"),
                {"name": other_id, "id": state.kb_id},
            )
            for index, scope_id in enumerate(scopes):
                scope = {"provider": "integration", "scopeType": "account", "scopeId": scope_id}
                snapshot = await issue_runtime_snapshot_in_session(
                    session,
                    principal_key=principal_key,
                    session_family=uuid.uuid4(),
                    context_document={"runtime": {"scopePath": [scope]}},
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                    tenant_name=TENANT,
                    principal_id=f"kb-delete-{principal_key}",
                    principal_type="user",
                    provider="integration",
                    canonical_partition_key=f"integration:{scope_id}",
                    policy_revision=uuid.uuid4(),
                    policy_digest="a" * 64,
                    scope_path=[scope],
                    resource_keys=[f"knowledge_base:{state.kb_id if index == 0 else other_id}"],
                )
                snapshots.append(snapshot.snapshot_id)
                await session.execute(
                    text(
                        "INSERT INTO scoped_resource_bindings "
                        "(provider, scope_type, scope_id, resource_type, resource_id) "
                        "VALUES ('integration', 'account', :scope_id, :resource_type, :resource_id)"
                    ),
                    {
                        "scope_id": scope_id,
                        "resource_type": "knowledge_base",
                        "resource_id": state.kb_id if index == 0 else other_id,
                    },
                )
            await session.commit()
        monkeypatch.setattr(
            "framework.storage.s3_service.get_s3_service",
            lambda _tenant: SimpleNamespace(purge_kb_files=AsyncMock()),
        )
        monkeypatch.setattr(
            "framework.batch.kb_purge.get_s3_service",
            lambda _tenant: SimpleNamespace(purge_kb_files=AsyncMock()),
        )
        monkeypatch.setattr(
            "framework.batch.kb_object_purge.get_s3_service",
            lambda _tenant: SimpleNamespace(purge_kb_files=AsyncMock()),
        )
        monkeypatch.setattr("framework.batch.kb_purge.cleanup_kb_data", AsyncMock())
        if inactive:
            await AgentCatalogStore(db).update_agent(state.agent_id, {"is_active": False})
        result = await delete_kb_resources_by_identity(
            kb_id=state.kb_id, kb_name=other_id, include_legacy_uploads=False
        )
        assert result.verified is True
        if inactive:
            await AgentCatalogStore(db).update_agent(state.agent_id, {"is_active": True})
        await require_active_agent_tools(db, state.agent_id, ["get_cached_result"])
        assert await AgentAssignmentStore(db).get_knowledge_bases(state.agent_id) == []
        rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
        assert set(rows) == (INDEPENDENT_SEARCH_TOOL_NAMES if independent_search else set())
        async with db.async_session_factory() as session:
            revoked = list(
                (
                    await session.execute(
                        text("SELECT id, revoked_at IS NOT NULL FROM runtime_session_snapshots WHERE id = ANY(:ids)"),
                        {"ids": snapshots},
                    )
                ).all()
            )
            assert dict(revoked) == {snapshots[0]: True, snapshots[1]: False}
            assert list(
                (
                    await session.execute(
                        text("SELECT scope_id FROM scoped_resource_bindings WHERE scope_id = ANY(:scopes)"),
                        {"scopes": scopes},
                    )
                ).scalars()
            ) == [scopes[1]]
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM scoped_resource_bindings WHERE scope_id = ANY(:scopes)"), {"scopes": scopes}
            )
            await session.execute(
                text("DELETE FROM runtime_session_generations WHERE principal_key = :key"), {"key": principal_key}
            )
            await session.commit()


@pytest.mark.parametrize("operation", ["pause", "delete"])
async def test_kb_removal_waits_for_new_assignment_before_revoking_tools(lifecycle_state, operation):
    import asyncio

    from sqlalchemy import event

    from framework.knowledge_bases.kb_lifecycle import _delete_kb_database_state

    db, state = lifecycle_state
    requested = asyncio.Event()
    pids = []

    def observe(connection, _cursor, statement, _parameters, _context, _many):
        if "knowledge_bases" in statement and "FOR UPDATE" in statement:
            pids.append(connection.connection.driver_connection.get_server_pid())
            requested.set()

    event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
    task = None
    try:
        async with db.async_session_factory() as writer:
            await writer.begin()
            await AgentCatalogStore(db).assign_knowledge_base(state.agent_id, state.kb_id, session=writer)
            removal = (
                ContentCatalogStore(db).set_db_knowledge_base_available(state.kb_id, False)
                if operation == "pause"
                else _delete_kb_database_state(state.kb_id, state.agent_name)
            )
            task = asyncio.create_task(removal)
            await asyncio.wait_for(requested.wait(), timeout=5)
            async with db.async_session_factory() as observer, asyncio.timeout(5):
                while not await observer.scalar(
                    text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pids[0]}
                ):
                    await asyncio.sleep(0)
            await writer.commit()
        await asyncio.wait_for(task, timeout=10)
        assert await _assignment_rows(db, state.agent_id) == []
        assert await AgentAssignmentStore(db).get_knowledge_bases(state.agent_id) == (
            [state.kb_id] if operation == "pause" else []
        )
        with pytest.raises(AgentToolAuthorityError, match="retrieval"):
            await require_active_agent_tools(db, state.agent_id, ["retrieval"])
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", observe)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_kb_delete_locks_owner_before_junction_writes_during_unassignment(lifecycle_state, monkeypatch):
    """Deletion cannot hold the junction row while waiting for its owner's lock."""
    import asyncio

    from sqlalchemy import event

    import framework.catalog_authoring.resource_assignments as assignments
    from framework.knowledge_bases.kb_lifecycle import _delete_kb_database_state

    db, state = lifecycle_state
    await AgentCatalogStore(db).assign_knowledge_base(state.agent_id, state.kb_id)
    locked, release, deletion_waits = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_acquire = assignments.acquire_locks
    pids = []

    async def pause_unassign(session, keys):
        await real_acquire(session, keys)
        if asyncio.current_task().get_name() == "kb-unassign":
            locked.set()
            await release.wait()

    monkeypatch.setattr(assignments, "acquire_locks", pause_unassign)

    def observe(connection, _cursor, statement, parameters, _context, _many):
        if (
            "pg_advisory_xact_lock" in statement
            and f"agent:{state.agent_id}" in str(parameters)
            and asyncio.current_task().get_name() != "kb-unassign"
        ):
            pids.append(connection.connection.driver_connection.get_server_pid())
            deletion_waits.set()

    event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
    unassign = asyncio.create_task(
        AgentCatalogStore(db).unassign_knowledge_base(state.agent_id, state.kb_id), name="kb-unassign"
    )
    deletion = None
    try:
        await asyncio.wait_for(locked.wait(), timeout=5)
        deletion = asyncio.create_task(_delete_kb_database_state(state.kb_id, state.agent_name))
        await asyncio.wait_for(deletion_waits.wait(), timeout=5)
        async with db.async_session_factory() as observer, asyncio.timeout(5):
            while not await observer.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pids[0]}):
                await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(unassign, deletion), timeout=10)
        assert await AgentAssignmentStore(db).get_knowledge_bases(state.agent_id) == []
        assert await _assignment_rows(db, state.agent_id) == []
    finally:
        release.set()
        event.remove(db.engine.sync_engine, "before_cursor_execute", observe)
        for task in (unassign, deletion):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["automatic", "tool_calls", "both"])
@pytest.mark.parametrize("use_override", [False, True])
async def test_kb_runtime_tools_follow_explicit_scope_with_or_without_prefetch(lifecycle_state, mode, use_override):
    from framework.execution.runtime_context import RuntimeContext

    db, state = lifecycle_state
    await AgentCatalogStore(db).assign_knowledge_base(state.agent_id, state.kb_id)
    registry = DatabaseBackedRegistry(cache_enabled=False)
    agent = await registry.get_agent_by_name(state.agent_name, use_cache=False)
    agent.config.retrieval_mode = ("both" if mode == "automatic" else "automatic") if use_override else mode
    prepared = await agent.with_runtime_tool_catalog()
    for scope in ([state.kb_id], []):
        names = prepared.resolve_selected_tool_names(
            None,
            request_context=RuntimeContext(
                memory_enabled=True, knowledge_bases=scope, retrieval_mode=mode if use_override else None
            ),
        )
        expected = set(KB_CAPABILITY_TOOL_NAMES) if scope else {"view_file"}
        assert set(KB_CAPABILITY_TOOL_NAMES).intersection(names) == expected
    # A per-run switch must leave the durable KB and its tools intact.
    assert await AgentAssignmentStore(db).get_knowledge_bases(state.agent_id) == [state.kb_id]
    rows = await _assignment_rows(db, state.agent_id)
    assert {row.name for row in rows if row.is_active} == set(KB_CAPABILITY_TOOL_NAMES)


@pytest.mark.asyncio
async def test_real_owner_registry_manifest_direct_run_and_last_kb_lifecycle(lifecycle_state):
    db, state = lifecycle_state

    await AgentCatalogStore(db).assign_knowledge_base(state.agent_id, state.kb_id)
    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert set(rows) == set(KB_CAPABILITY_TOOL_NAMES)
    assert all(row.is_active for row in rows.values())
    assert rows["retrieval"].config[REQUIREMENT_CONFIG_KEY] is True
    assert rows["read_kb_document"].config[REQUIREMENT_CONFIG_KEY] is True

    # Build through the real DB-backed registry, then project the exact
    # runtime catalog used by the manifest endpoint.
    registry = DatabaseBackedRegistry(cache_enabled=False)
    runtime_agent = await registry.get_agent_by_name(state.agent_name, use_cache=False)
    assert runtime_agent is not None
    manifest_names = {entry["name"] for entry in manifest_tools(runtime_agent)}
    assert manifest_names >= {"retrieval", "read_kb_document"}
    assert "list_knowledge_bases" not in manifest_names

    assignments = await get_active_agent_tool_assignments(db, [state.agent_id])
    assert set(assignments[state.agent_id].tool_names) >= set(KB_CAPABILITY_TOOL_NAMES)
    await require_active_agent_tools(db, state.agent_id, KB_CAPABILITY_TOOL_NAMES)

    # Removing the last active KB deletes the marker-owned bundle.
    await AgentCatalogStore(db).unassign_knowledge_base(state.agent_id, state.kb_id)
    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert rows == {}

    # A decorator/default assignment is system-owned but not KB-owned. It is
    # deliberately present before the next convergence so last-KB removal
    # proves ownership transfer does not erase it.
    await _insert_decorator_default(db, state)
    await AgentCatalogStore(db).assign_knowledge_base(state.agent_id, state.kb_id)
    await AgentCatalogStore(db).unassign_knowledge_base(state.agent_id, state.kb_id)
    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert rows["retrieval"].is_active is True
    assert rows["retrieval"].assignment_source == "system_default"
    assert rows["retrieval"].config == {"decorator": "default"}
    assert "list_knowledge_bases" not in rows
    assert rows["read_kb_document"].is_active is True
    assert rows["read_kb_document"].config[REQUIREMENT_CONFIG_KEY] is True
    assert rows["read_kb_document"].config["_required_by"] == ["Tool: retrieval"]

    # A legacy explicit opt-out is overridden while the KB needs retrieval,
    # then restored when its final requirement disappears.
    await AgentCatalogStore(db).assign_knowledge_base(state.agent_id, state.kb_id)
    async with db.async_session_factory() as session:
        await session.execute(
            text("""
                UPDATE agent_tools
                SET archived_at = now(),
                    assignment_source = 'user',
                    config = '{"disabled_reason":"user choice"}'::jsonb
                WHERE agent_id = :agent_id
                  AND tool_id = CAST(:tool_id AS uuid)
            """),
            {"agent_id": state.agent_id, "tool_id": state.retrieval_id},
        )
        await session.commit()
    await sync_agent_tool_requirements(db, agent_ids=[state.agent_id])

    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert rows["retrieval"].is_active is True
    assert rows["retrieval"].assignment_source == "system_default"
    assert rows["retrieval"].config[USER_DISABLED_CONFIG_KEY] is True
    await require_active_agent_tools(db, state.agent_id, {"retrieval"})

    await AgentCatalogStore(db).unassign_knowledge_base(state.agent_id, state.kb_id)
    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert rows["retrieval"].assignment_source == "user"
    assert rows["retrieval"].is_active is False
    with pytest.raises(AgentToolAuthorityError):
        await require_active_agent_tools(db, state.agent_id, {"retrieval"})
    assert "list_knowledge_bases" not in rows
    assert "read_kb_document" not in rows


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_tool_ids", [None, []])
async def test_partial_and_exact_tool_edits_preserve_kb_capability_lifecycle(
    lifecycle_state,
    requested_tool_ids: list[str] | None,
):
    db, state = lifecycle_state

    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).update_agent_configuration_in_session(
            session,
            state.agent_id,
            {},
            tool_ids=requested_tool_ids,
            kb_ids=[state.kb_id],
        )
        await session.commit()

    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert set(rows) == set(KB_CAPABILITY_TOOL_NAMES)
    assert all(row.assignment_source == "system_default" for row in rows.values())
    assert all(row.config[REQUIREMENT_CONFIG_KEY] is True for row in rows.values())

    # A later exact tool save includes the hydrated capability ids, but that
    # round-trip must not convert marker-owned rows into durable user choices.
    async with db.async_session_factory() as session:
        current_tool_ids = [
            row.tool_id
            for row in (
                await session.execute(
                    text("SELECT tool_id::text AS tool_id FROM agent_tools WHERE agent_id=:id AND archived_at IS NULL"),
                    {"id": state.agent_id},
                )
            ).all()
        ]
        await AgentCatalogStore(db).update_agent_configuration_in_session(
            session,
            state.agent_id,
            {},
            tool_ids=current_tool_ids,
        )
        await session.commit()

    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert all(row.assignment_source == "system_default" for row in rows.values())

    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).update_agent_configuration_in_session(
            session,
            state.agent_id,
            {},
            tool_ids=requested_tool_ids,
            kb_ids=[],
        )
        await session.commit()

    assert await _assignment_rows(db, state.agent_id) == []


@pytest.mark.asyncio
async def test_resource_update_applies_new_kb_capability_tool_approval(lifecycle_state):
    db, state = lifecycle_state

    await update_agent_configuration(
        db, state.agent_id, {}, kb_ids=[state.kb_id], tool_approval_overrides={state.retrieval_id: True}
    )

    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert rows["retrieval"].assignment_source == "system_default"
    assert rows["retrieval"].config == {
        REQUIREMENT_CONFIG_KEY: True,
        "_required_by": ["Knowledge bases"],
        "require_approval": True,
    }

    await update_agent_configuration(db, state.agent_id, {}, kb_ids=[])
    assert await _assignment_rows(db, state.agent_id) == []


@pytest.mark.asyncio
async def test_sub_agent_creation_keeps_kb_capability_tools_system_owned(lifecycle_state):
    db, state = lifecycle_state
    created = await AgentConfigurationService.create_agent(
        user_id=state.agent_id,
        name=f"KB Capability Child {uuid.uuid4().hex}",
        description="temporary integration-test child agent",
        tool_ids=[],
        kb_ids=[state.kb_id],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
        parent_ids=[state.agent_id],
    )
    try:
        rows = {row.name: row for row in await _assignment_rows(db, created.id)}
        assert set(rows) == set(KB_CAPABILITY_TOOL_NAMES)
        assert all(row.assignment_source == "system_default" for row in rows.values())
        assert all(row.config[REQUIREMENT_CONFIG_KEY] is True for row in rows.values())
    finally:
        await _delete_lifecycle_agent(db, created.id)


@pytest.mark.asyncio
async def test_sub_agent_creation_applies_kb_capability_tool_approval(lifecycle_state):
    db, state = lifecycle_state
    created = await AgentConfigurationService.create_agent(
        user_id=state.agent_id,
        name=f"KB Capability Approval Child {uuid.uuid4().hex}",
        description="temporary integration-test child agent",
        tool_ids=[],
        kb_ids=[state.kb_id],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
        tool_approval_overrides={state.retrieval_id: True},
        parent_ids=[state.agent_id],
    )
    try:
        rows = {row.name: row for row in await _assignment_rows(db, created.id)}
        assert rows["retrieval"].assignment_source == "system_default"
        assert rows["retrieval"].config == {
            REQUIREMENT_CONFIG_KEY: True,
            "_required_by": ["Knowledge bases"],
            "require_approval": True,
        }
    finally:
        await _delete_lifecycle_agent(db, created.id)


@pytest.mark.asyncio
async def test_real_owner_convergence_rolls_back_with_kb_assignment(lifecycle_state):
    db, state = lifecycle_state

    with pytest.raises(RuntimeError, match="rollback owner transaction"):
        async with db.async_session_factory() as session:
            async with session.begin():
                await session.execute(
                    text("""
                        INSERT INTO agent_knowledge_bases (agent_id, knowledge_base_id, archived_at)
                        VALUES (:agent_id, CAST(:kb_id AS uuid), NULL)
                        ON CONFLICT (agent_id, knowledge_base_id) DO UPDATE SET archived_at = NULL
                    """),
                    {"agent_id": state.agent_id, "kb_id": state.kb_id},
                )
                await sync_agent_tool_requirements(
                    db,
                    agent_ids=[state.agent_id],
                    session=session,
                )
                raise RuntimeError("rollback owner transaction")

    async with db.async_session_factory() as session:
        kb_count = (
            await session.execute(
                text("""
                    SELECT count(*)
                    FROM agent_knowledge_bases
                    WHERE agent_id = :agent_id
                      AND knowledge_base_id = CAST(:kb_id AS uuid)
                      AND archived_at IS NULL
                """),
                {"agent_id": state.agent_id, "kb_id": state.kb_id},
            )
        ).scalar_one()
        marker_count = (
            await session.execute(
                text("""
                    SELECT count(*)
                    FROM agent_tools at
                    JOIN tools t ON t.id = at.tool_id
                    WHERE at.agent_id = :agent_id
                      AND t.name = ANY(:tool_names)
                      AND COALESCE(at.config, '{}'::jsonb)->>'_managed_by_kb_capability' = 'true'
                """),
                {"agent_id": state.agent_id, "tool_names": list(KB_CAPABILITY_TOOL_NAMES)},
            )
        ).scalar_one()
    assert kb_count == 0
    assert marker_count == 0
