"""Execution graph reads stay bounded and release leases before remote work."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.agents import agent_build_snapshot
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.agent_relationship_authority_service import (
    InactiveSubAgentRelationshipError,
    get_active_sub_agent_relationships,
    require_active_sub_agent_relationships,
)
from agentflow_core.config.database_pool import DB_POOL_SIZE_DEFAULT
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, AgentSubagents, AgentTools, ToolModel
from agentflow_core.tools import assigned_catalog
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool import Tool

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.usefixtures("default_database_pool")
async def test_execution_graph_uses_one_read_phase_and_preserves_live_policy(processing_tenant, monkeypatch):
    db = await get_database()
    ids = [str(uuid4()) for _ in range(50)]
    tool_id = uuid4()
    name = f"snapshot_tool_{uuid4().hex}"
    runtime_tool = Tool(name=name, description="Snapshot fixture", func=lambda: None)
    original_get_tool = tool_registry.get_tool
    monkeypatch.setattr(tool_registry, "get_tool", lambda key: runtime_tool if key == name else original_get_tool(key))
    async with db.async_session_factory() as session:
        session.add_all(
            [Agent(id=agent_id, name=f"SnapshotAgent{i}", is_system_agent=False) for i, agent_id in enumerate(ids)]
        )
        session.add(
            ToolModel(
                is_public=True,
                id=tool_id,
                name=name,
                description="Fixture",
                source="system",
                configuration={"require_approval": True},
            )
        )
        await session.flush()
        session.add_all([AgentTools(agent_id=agent_id, tool_id=tool_id) for agent_id in ids])
        session.add_all(
            [
                AgentSubagents(parent_id=ids[0], child_id=agent_id, config={"require_approval": True})
                for agent_id in ids[1:]
            ]
        )
        await session.commit()
    engine = db.engine.sync_engine
    assert engine.pool.size() == DB_POOL_SIZE_DEFAULT
    statements, checkouts, opens = [], [], []

    def query(_conn, _cursor, sql, _params, _context, _many):
        statements.append(sql)

    def checkout(*_args):
        checkouts.append(1)

    def connect(*_args):
        opens.append(1)

    async def availability(tools, **_kwargs):
        assert engine.pool.checkedout() == 0, "Runtime availability held a DB lease"
        await asyncio.sleep(0)
        return tools

    original_mapping = agent_build_snapshot.agent_model_to_config

    def map_without_lease(row):
        assert engine.pool.checkedout() == 0, "Configuration validation held a DB lease"
        return original_mapping(row)

    original_relationships = agent_build_snapshot.sub_agent_relationships_from_rows

    def relationships_without_lease(parent_ids, rows):
        assert engine.pool.checkedout() == 0, "Relationship policy validation held a DB lease"
        return original_relationships(parent_ids, rows)

    monkeypatch.setattr(agent_build_snapshot, "sub_agent_relationships_from_rows", relationships_without_lease)
    monkeypatch.setattr(agent_build_snapshot, "agent_model_to_config", map_without_lease)
    monkeypatch.setattr(assigned_catalog, "filter_required_integration_tools", availability)
    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    event.listen(engine, "connect", connect)
    try:
        for count in (1, 10, 50):
            async with db.async_session_factory() as session:
                await session.execute(
                    text(
                        "UPDATE agents SET archived_at = CASE WHEN id = ANY(:ids) THEN NULL ELSE "
                        "now() END WHERE id = ANY(:owned)"
                    ),
                    {"ids": ids[:count], "owned": ids},
                )
                await session.commit()
            statements.clear()
            checkouts.clear()
            opens.clear()
            root = await AgentFactory.create_from_db(ids[0])
            assert root._db_agent_id == ids[0]
            assert len(root.list_sub_agent_ids()) == count - 1
            if count > 1:
                assert root.tool_manager.get_effective_approval_config("SnapshotAgent1").enabled
            # Another tenant can sync the process-wide definition after this graph was built.
            runtime_tool.bind_catalog_id(str(uuid4()))
            assigned = root.tool_manager.get_tool_by_id(str(tool_id))
            assert isinstance(assigned, Tool) and assigned.func is runtime_tool.func
            assert assigned.id == str(tool_id) and assigned is root.tool_manager.get_tool(name)
            assert root.tool_manager._approval_overrides[name].enabled is True
            assert len(statements) == 3
            assert all(sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in statements)
            assert len(checkouts) == 1 and opens == []
            assert engine.pool.checkedout() == 0
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agent_tools SET config = '{\"require_approval\": false}' WHERE agent_id = :id"),
                {"id": ids[0]},
            )
            await session.commit()
        changed = await AgentFactory.create_from_db(ids[0])
        assert changed.tool_manager._approval_overrides[name] is None
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET available = false WHERE id = :id"), {"id": tool_id})
            await session.commit()
        revoked = await AgentFactory.create_from_db(ids[0])
        assert revoked.tool_manager.get_tool(name) is None
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
        event.remove(engine, "connect", connect)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": ids})
            await session.execute(text("DELETE FROM tools WHERE id = :id"), {"id": tool_id})
            await session.commit()


async def test_snapshot_preserves_shared_edges_and_excludes_inactive_nodes_and_edges(processing_tenant):
    from agentflow_core.agents.agent_build_snapshot import load_agent_build_snapshot

    db = await get_database()
    root, left, right, leaf, inactive, unlinked = [str(uuid4()) for _ in range(6)]
    ids = [root, left, right, leaf, inactive, unlinked]
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(
                    id=agent_id,
                    name=f"SharedEdges{uuid4().hex}",
                    is_system_agent=False,
                    archived_at=None if agent_id != inactive else datetime.now(UTC),
                    extra_metadata={"policy": {"version": 1}},
                )
                for agent_id in ids
            ]
        )
        await session.flush()
        session.add_all(
            [
                AgentSubagents(parent_id=parent, child_id=child, archived_at=None if active else datetime.now(UTC))
                for parent, child, active in [
                    (root, left, True),
                    (root, right, True),
                    (left, leaf, True),
                    (right, leaf, True),
                    (root, inactive, True),
                    (left, unlinked, False),
                ]
            ]
        )
        await session.commit()
    try:
        snapshot = await load_agent_build_snapshot(db, root)
        assert set(snapshot.configs) == {root, left, right, leaf}
        assert [edge.child_id for edge in snapshot.relationships[root]] == sorted([left, right])
        (left_edge,) = snapshot.relationships[left]
        (right_edge,) = snapshot.relationships[right]
        assert left_edge.child_id == right_edge.child_id == leaf
        assert left_edge.fingerprint == right_edge.fingerprint
        assert snapshot.relationships[leaf] == ()
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agents SET extra_metadata=CAST(:metadata AS json) WHERE id=:id"),
                {"id": leaf, "metadata": '{"policy":{"version":2}}'},
            )
            await session.commit()
        fresh = await load_agent_build_snapshot(db, root)
        assert fresh.relationships[left][0].fingerprint != left_edge.fingerprint
        assert fresh.relationships[left][0].fingerprint == fresh.relationships[right][0].fingerprint
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id=ANY(:ids)"), {"ids": ids})
            await session.commit()


async def test_snapshot_relationship_fingerprints_equal_the_live_recheck(processing_tenant):
    """The snapshot hashes child policy from ORM node rows, the live recheck from raw SQL rows.

    Cache validation and dispatch compare the two, so they must stay byte-equal.
    """
    from agentflow_core.agents.agent_build_snapshot import load_agent_build_snapshot

    db = await get_database()
    metadata = [
        {"policy": {"version": 1}},
        None,
        {},
        {"unicode": "caf\u00e9 \u2603", "float": 0.1, "big": 12345678901234567890, "exp": 1e-7},
        {"nested": {"b": [1, 2.5, None, True, {"z": "y"}], "a": ""}, "zeta": 1, "alpha": 2},
    ]
    root, leaf = str(uuid4()), str(uuid4())
    children = [str(uuid4()) for _ in metadata]
    ids = [root, *children, leaf]
    async with db.async_session_factory() as session:
        session.add(Agent(id=root, name=f"Fingerprint{uuid4().hex}", is_system_agent=False))
        session.add(
            Agent(id=leaf, name=f"Fingerprint{uuid4().hex}", is_system_agent=False, extra_metadata={"leaf": True})
        )
        session.add_all(
            [
                Agent(id=child, name=f"Fingerprint{uuid4().hex}", is_system_agent=False, extra_metadata=value)
                for child, value in zip(children, metadata, strict=True)
            ]
        )
        await session.flush()
        session.add_all([AgentSubagents(parent_id=root, child_id=child) for child in children])
        session.add_all([AgentSubagents(parent_id=child, child_id=leaf) for child in children[:2]])
        await session.commit()
        # Whole-second and microsecond timestamps both go through str().
        for child, stamp in [
            (children[0], datetime(2026, 1, 2, 3, 4, 5)),
            (children[1], datetime(2026, 1, 2, 3, 4, 5, 100)),
        ]:
            await session.execute(
                text("UPDATE agents SET updated_at = :stamp WHERE id = :id"), {"id": child, "stamp": stamp}
            )
        await session.commit()
    try:
        snapshot = await load_agent_build_snapshot(db, root)
        live = await get_active_sub_agent_relationships(db, ids)
        assert set(snapshot.relationships) == set(ids)
        assert len(snapshot.relationships[root]) == len(metadata)
        for parent in ids:
            assert snapshot.relationships[parent] == live[parent], parent
        # The dispatch-time recheck accepts the fingerprints a built agent carries.
        agent = await AgentFactory.create_from_db(root)
        assert set(agent._active_sub_agent_fingerprints) == set(children)
        await require_active_sub_agent_relationships(db, root, set(children), agent._active_sub_agent_fingerprints)
        # A cold worker converges the same definition while the parent still
        # holds this snapshot. No configuration changed, so dispatch stays valid.
        await AgentDefinitionStore(db).upsert_agent({"agent_id": children[0], "metadata": metadata[0]})
        await require_active_sub_agent_relationships(db, root, set(children), agent._active_sub_agent_fingerprints)
        # A real configuration change still refuses the stale runtime.
        await AgentDefinitionStore(db).upsert_agent(
            {"agent_id": children[0], "description": "Changed execution policy"}
        )
        with pytest.raises(InactiveSubAgentRelationshipError, match=children[0]):
            await require_active_sub_agent_relationships(db, root, set(children), agent._active_sub_agent_fingerprints)
        cleared = await AgentDefinitionStore(db).upsert_agent(
            {"agent_id": children[0], "description": None, "metadata": None}, clear_none_keys={"description"}
        )
        assert cleared.description is None
        assert cleared.metadata == metadata[0]
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id=ANY(:ids)"), {"ids": ids})
            await session.commit()


async def test_cancelled_root_drains_its_snapshot_query(processing_tenant, monkeypatch):
    db = await get_database()
    root_id = str(uuid4())
    async with db.async_session_factory() as session:
        session.add(Agent(id=root_id, name=f"DrainedSnapshot{uuid4().hex}", is_system_agent=False))
        await session.commit()
    query_started = asyncio.Event()

    async def slow_snapshot_read(store, _agent_ids, *, session):
        # The snapshot's own read lease runs a query that would outlive the cancelled build.
        query_started.set()
        await session.execute(text("SELECT pg_sleep(30)"))
        raise AssertionError("Cancelled snapshot completed")

    monkeypatch.setattr(AgentAssignmentStore, "get_knowledge_bases_by_agent_ids", slow_snapshot_read)
    try:
        task = asyncio.create_task(AgentFactory.create_from_db(root_id))
        await query_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert db.engine.sync_engine.pool.checkedout() == 0
        async with db.async_session_factory() as session:
            assert await session.scalar(text("SELECT 1")) == 1
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": root_id})
            await session.commit()


async def test_overlapping_builds_share_only_snapshot_work_and_one_cancel_does_not_abort_another(
    processing_tenant, monkeypatch
):

    db = await get_database()
    root_id = str(uuid4())
    async with db.async_session_factory() as session:
        session.add(Agent(id=root_id, name=f"SharedSnapshot{uuid4().hex}", is_system_agent=False))
        await session.commit()
    started, release = asyncio.Event(), asyncio.Event()
    reads = []
    original_read = AgentAssignmentStore.get_knowledge_bases_by_agent_ids

    async def blocked_read(store, agent_ids, **kwargs):
        # One snapshot read reaches the knowledge-base read once, on its own lease.
        reads.append(1)
        started.set()
        await release.wait()
        return await original_read(store, agent_ids, **kwargs)

    monkeypatch.setattr(AgentAssignmentStore, "get_knowledge_bases_by_agent_ids", blocked_read)
    first = asyncio.create_task(AgentFactory.create_from_db(root_id))
    second = asyncio.create_task(AgentFactory.create_from_db(root_id))
    await started.wait()
    try:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        surviving = await asyncio.wait_for(second, timeout=5)
        assert reads == [1]
        fresh = await AgentFactory.create_from_db(root_id)
        assert reads == [1, 1]  # no cross-request TTL cache
        assert surviving is not fresh and surviving.config is not fresh.config
        surviving.config.metadata["fixture_mutation"] = True
        assert "fixture_mutation" not in fresh.config.metadata
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        release.set()
        for task in (first, second):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": root_id})
            await session.commit()


async def test_snapshot_copy_is_avoided_for_a_single_owner_and_overlapping_owners_are_isolated(
    processing_tenant, monkeypatch
):
    db = await get_database()
    root_id, tool_id = str(uuid4()), uuid4()
    tool_name = f"ownership_tool_{uuid4().hex}"
    async with db.async_session_factory() as session:
        session.add(Agent(id=root_id, name=f"Ownership{uuid4().hex}", is_system_agent=False))
        session.add(
            ToolModel(
                is_public=True, id=tool_id, name=tool_name, source="custom", configuration={"nested": {"value": 1}}
            )
        )
        await session.flush()
        session.add(AgentTools(agent_id=root_id, tool_id=tool_id, config={"nested": {"value": 2}}))
        await session.commit()
    started, release = asyncio.Event(), asyncio.Event()
    original_read, original_copy = AgentAssignmentStore.get_knowledge_bases_by_agent_ids, agent_build_snapshot.deepcopy
    copies = []

    def copy_snapshot(value):
        copies.append(1)
        return original_copy(value)

    async def paused_read(store, agent_ids, **kwargs):
        started.set()
        await release.wait()
        return await original_read(store, agent_ids, **kwargs)

    monkeypatch.setattr(agent_build_snapshot, "deepcopy", copy_snapshot)
    first = second = None
    try:
        single = await agent_build_snapshot.load_agent_build_snapshot(db, root_id)
        assert copies == [], "The only builder must not recursively copy a detached snapshot"
        monkeypatch.setattr(AgentAssignmentStore, "get_knowledge_bases_by_agent_ids", paused_read)
        first = asyncio.create_task(agent_build_snapshot.load_agent_build_snapshot(db, root_id))
        await started.wait()
        second = asyncio.create_task(agent_build_snapshot.load_agent_build_snapshot(db, root_id))
        # Give the second caller a scheduling turn to join the blocked read.
        await asyncio.sleep(0)
        release.set()
        left, right = await asyncio.gather(first, second)
        assert copies == [1], "Two owners need one copy; the final owner receives the original"
        left.configs[root_id].llm_config["temperature"] = 0.2
        left.tools[tool_name].configuration["nested"]["value"] = 99
        left.assignment_policies[root_id][tool_name]["nested"]["value"] = 99
        assert right.configs[root_id].llm_config == single.configs[root_id].llm_config
        assert right.tools[tool_name].configuration == {"nested": {"value": 1}}
        assert right.assignment_policies[root_id][tool_name] == {"nested": {"value": 2}}
        fresh = await agent_build_snapshot.load_agent_build_snapshot(db, root_id)
        assert fresh.tools[tool_name].configuration == {"nested": {"value": 1}}
        assert fresh.assignment_policies[root_id][tool_name] == {"nested": {"value": 2}}
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        release.set()
        for task in (first, second):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id=:id"), {"id": root_id})
            await session.execute(text("DELETE FROM tools WHERE id=:id"), {"id": tool_id})
            await session.commit()


async def test_malformed_rows_under_an_integration_gated_child_do_not_fail_the_root(processing_tenant, monkeypatch):
    """The snapshot reads the whole reachable graph, but only built agents may fail the build."""
    monkeypatch.setattr("agentflow_core.agents.agent_factory.AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)

    async def available(agent_name, **_kwargs):
        return not agent_name.startswith("Gated")

    monkeypatch.setattr("agentflow_core.integrations.availability.agent_available_for_integrations", available)
    db = await get_database()
    root, child, grandchild = (str(uuid4()) for _ in range(3))
    tool_id = uuid4()
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=root, name=f"Root{uuid4().hex[:6]}", is_system_agent=False),
                Agent(id=child, name=f"Gated{uuid4().hex[:6]}", is_system_agent=False),
                Agent(id=grandchild, name=f"Leaf{uuid4().hex[:6]}", is_system_agent=False),
                ToolModel(
                    is_public=True, id=tool_id, name=f"gated_tool_{uuid4().hex}", description="Fixture", source="custom"
                ),
            ]
        )
        await session.flush()
        session.add(AgentTools(agent_id=child, tool_id=tool_id))
        session.add_all(
            [AgentSubagents(parent_id=root, child_id=child), AgentSubagents(parent_id=child, child_id=grandchild)]
        )
        await session.flush()
        # agents.extra_metadata cannot hold a non-object (ck_agents_extra_metadata_jsonb_type); tools.configuration can.
        await session.execute(text("UPDATE tools SET configuration = '[1]'::jsonb WHERE id = :id"), {"id": tool_id})
        await session.commit()
    checkouts = []

    def checkout(*_args):
        checkouts.append(1)

    engine = db.engine.sync_engine
    event.listen(engine, "checkout", checkout)
    try:
        agent = await AgentFactory.create_from_db(root)
        assert agent.list_sub_agent_ids() == []
        assert len(checkouts) == 1
        # The malformed agent itself still refuses to build, as before.
        with pytest.raises(ValueError, match="must be an object or null"):
            await AgentFactory.create_from_db(child)
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [root, child, grandchild]})
            await session.execute(text("DELETE FROM tools WHERE id = :id"), {"id": tool_id})
            await session.commit()


async def test_cold_registry_build_needs_no_catalog_revision_marker(owned_tenant, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.asgi import app
    from agentflow_core.app.endpoints import agents, shared
    from agentflow_core.app.middleware.auth import get_current_user
    from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
    from tests.fixtures.principals import authenticated_principal_fixture

    db = await get_database()
    agent_id = str(uuid4())
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"ColdBuild{uuid4().hex[:6]}", is_system_agent=False, voice="friendly"))
        await session.commit()
    registry = DatabaseBackedRegistry()
    monkeypatch.delenv("TENANT", raising=False)
    monkeypatch.delenv("PREWARM_TENANTS", raising=False)
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(shared, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"auth0|rollback-{uuid4()}", tenant_name=owned_tenant)
    monkeypatch.setattr(app, "dependency_overrides", {**app.dependency_overrides, get_current_user: lambda: principal})
    # The first HTTP read must initialize this existing tenant without prewarming
    # or a deployment-time catalog selection. Keep the real bootstrap here.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/api/v1/agents")
    assert response.status_code == 200, response.text
    assert agent_id in {row["id"] for row in response.json()}
    statements, checkouts = [], []
    engine = db.engine.sync_engine

    def query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    def checkout(*_args):
        checkouts.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        agent = await shared.get_agent_by_id(agent_id)
        assert agent is not None and agent.id == agent_id
        assert len(checkouts) == 1
        assert not any("system_catalog_state" in statement for statement in statements)
        assert agent.config.voice == "friendly"
        assert engine.pool.checkedout() == 0

        cached = await registry.get_agent_by_id(agent_id)
        assert await registry.get_agent_by_id(agent_id) is cached
        assert not any("system_catalog_state" in statement for statement in statements)
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()


@pytest.mark.parametrize("caller", ["direct", "follow_up", "batch_fallback", "lazy_sub_agent"])
async def test_all_build_callers_work_without_catalog_revision_selection(owned_tenant, monkeypatch, caller):
    """Registry, follow-up, batch and lazy builds require no deployment selection."""
    from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
    from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.workers import agent_jobs as processor
    from tests.fixtures.principals import canonical_test_user_id

    db = await get_database()
    agent_id, child_id = str(uuid4()), str(uuid4())
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=agent_id, name=f"Admitted{uuid4().hex[:6]}", is_system_agent=False),
                Agent(id=child_id, name=f"Lazy{uuid4().hex[:6]}", is_system_agent=False),
            ]
        )
        await session.commit()
    owner_id = canonical_test_user_id(f"build-caller-{uuid4().hex}")
    conversation = await ConversationService.create_conversation(
        owner_user_id=owner_id, agent_id=agent_id, title="no catalog marker"
    )
    registry = DatabaseBackedRegistry()
    await registry._ensure_tenant_initialized()  # the tenant's agent names are loaded once
    parent = await AgentFactory.create_from_db(agent_id)
    parent.register_sub_agent_id(child_id)
    runs = []
    build = AgentFactory.create_from_db.__func__

    async def build_without_llm(cls, built_id, *args, **kwargs):
        agent = await build(cls, built_id, *args, **kwargs)

        async def run(**_kwargs):
            runs.append(built_id)
            return
            yield  # pragma: no cover

        object.__setattr__(agent, "run", run)
        return agent

    statements, checkouts = [], []
    engine = db.engine.sync_engine

    def query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    def checkout(*_args):
        checkouts.append(1)

    try:
        loaded = await registry.get_agent_by_id(agent_id, use_cache=False)
        assert loaded is not None and loaded.id == agent_id

        if caller == "direct":
            event.listen(engine, "before_cursor_execute", query)
            event.listen(engine, "checkout", checkout)
            try:
                agent = await AgentFactory.create_from_db(agent_id)
            finally:
                event.remove(engine, "before_cursor_execute", query)
                event.remove(engine, "checkout", checkout)
            assert agent._db_agent_id == agent_id
            assert len(statements) == 3 and len(checkouts) == 1
            assert not any("system_catalog_state" in statement for statement in statements)
        elif caller == "follow_up":
            monkeypatch.setattr(AgentFactory, "create_from_db", classmethod(build_without_llm))
            seed_part_id = f"seed_{uuid4().hex}"
            result = await trigger_agent_follow_up(
                conversation_id=conversation.id,
                prompt="hidden follow-up prompt",
                seed_part_id=seed_part_id,
                trigger_type="fixture",
                trigger_display="fixture",
                call_id_prefix="fixture",
                run_user_id=owner_id,
                root_call_id=f"fixture_{uuid4().hex}",
            )
            assert result.skipped is False and runs == [agent_id]
            assert await ConversationService.get_conversation_part(seed_part_id) is not None
        elif caller == "batch_fallback":
            monkeypatch.setattr(shared_registry.agent_registry_slot, "value", registry)
            agent = await processor._load_async_job_parent_agent(agent_id)
            assert agent._db_agent_id == agent_id
        else:
            child = await parent.get_sub_agent(child_id)
            assert child is not None and child._db_agent_id == child_id
        assert engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM conversations WHERE id = :id"), {"id": conversation.id})
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [agent_id, child_id]})
            await session.commit()


async def test_sub_agent_attached_between_the_snapshot_reads_does_not_fail_the_build(processing_tenant, monkeypatch):
    """Agents and relationships come from one repeatable-read snapshot."""
    db = await get_database()
    root, child = str(uuid4()), str(uuid4())
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=root, name=f"Root{uuid4().hex[:6]}", is_system_agent=False),
                Agent(id=child, name=f"Child{uuid4().hex[:6]}", is_system_agent=False),
            ]
        )
        await session.commit()
    load_knowledge_bases = AgentAssignmentStore.get_knowledge_bases_by_agent_ids
    isolation = []

    async def attach_then_load(store, ids, *, session):
        isolation.append((await session.execute(text("SHOW transaction_isolation"))).scalar())

        # Another request (its own task) attaches an existing agent after the agents-and-relationships read
        # and before the snapshot's later reads.
        async def attach() -> None:
            async with db.async_session_factory() as other:
                other.add(AgentSubagents(parent_id=root, child_id=child))
                await other.commit()

        await asyncio.create_task(attach())
        return await load_knowledge_bases(store, ids, session=session)

    monkeypatch.setattr(AgentAssignmentStore, "get_knowledge_bases_by_agent_ids", attach_then_load)
    try:
        agent = await AgentFactory.create_from_db(root)
        assert agent.id == root
        assert isolation == ["repeatable read"]
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [root, child]})
            await session.commit()


async def test_archived_sub_agent_link_is_hidden_and_reassigning_restores_the_row(
    _legacy_lifecycle_database, processing_tool_catalog
):
    """Fails when a sub-agent link removed through the configuration service (which sets ``archived_at``) still
    reaches a reader, including the handoff authority and the parent's build snapshot (composition), when assigning
    the sub-agent again does not restore the same row, or when the legacy ``is_active`` stops following
    ``archived_at`` (CQ-093)."""
    from agentflow_core.agents.agent_build_snapshot import load_agent_build_snapshot
    from agentflow_core.agents.configuration_service import AgentConfigurationService
    from agentflow_core.catalog.agent_relationship_authority_service import get_active_sub_agent_child_ids
    from agentflow_core.catalog.evaluation_config_integrity import configuration_fingerprint

    db = await get_database()
    parent, child = str(uuid4()), str(uuid4())
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=parent, name=f"LinkParent{uuid4().hex[:6]}", is_system_agent=False),
                Agent(id=child, name=f"LinkChild{uuid4().hex[:6]}", is_system_agent=False),
            ]
        )
        await session.commit()

    async def readers() -> list[object]:
        snapshot = await load_agent_build_snapshot(db, parent)
        async with db.async_session_factory() as session:
            count = (
                await session.execute(text("SELECT sub_agent_count FROM agents WHERE id = :id"), {"id": parent})
            ).scalar_one()
        return [
            [link.child_id for link in (await get_active_sub_agent_relationships(db, [parent]))[parent]],
            [link.child_id for link in snapshot.relationships.get(parent, ())],
            sorted(snapshot.configs) == sorted([parent, child]),
            (await AgentConfigurationService.list_active_parent_ids_by_child([child])).get(child, []),
            child in await get_active_sub_agent_child_ids(db),
            count,
        ]

    async def stored() -> tuple[bool, bool, object]:
        async with db.async_session_factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT archived_at IS NULL AS live, is_active, created_at FROM agent_subagents "
                        "WHERE parent_id = :parent AND child_id = :child"
                    ),
                    {"parent": parent, "child": child},
                )
            ).one()
        return row.live, row.is_active, row.created_at

    live = [[child], [child], True, [parent], True, 1]
    try:
        await AgentConfigurationService.assign_sub_agent(parent, child)
        assert await readers() == live
        live_flag, legacy, created_at = await stored()
        assert (live_flag, legacy) == (True, True)
        fingerprint = await configuration_fingerprint(parent, "sub-agent-link-reader")

        await AgentConfigurationService.unassign_sub_agent(parent, child)
        assert await readers() == [[], [], False, [], False, 0]
        assert await stored() == (False, False, created_at)
        assert await configuration_fingerprint(parent, "sub-agent-link-reader") != fingerprint
        with pytest.raises(InactiveSubAgentRelationshipError):
            await require_active_sub_agent_relationships(db, parent, [child])

        await AgentConfigurationService.assign_sub_agent(parent, child)
        assert await readers() == live
        assert await stored() == (True, True, created_at)
        assert await configuration_fingerprint(parent, "sub-agent-link-reader") == fingerprint
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [parent, child]})
            await session.commit()
