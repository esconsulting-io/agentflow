"""Warm catalog reads must not bootstrap or hydrate runtimes as cardinality grows."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from app.endpoints import agents, mention_types
from framework.agents.agent_factory import AgentFactory
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.tenant_bootstrap import BootstrapResult
from framework.database.connection import get_database
from framework.database.migration_models import Agent, AgentSkills, AgentSubagents, AgentTools, SkillModel, ToolModel
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.workspace_keys import converge_platform_keys

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def _list_agents(principal) -> list[dict]:
    return [agent.model_dump(mode="json") for agent in await agents.list_agents(principal)]


@pytest.fixture(autouse=True)
def catalog_fixture_bootstrap(monkeypatch):
    async def converged(_db):
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", converged)


async def test_agent_list_is_read_only_bounded_and_observes_revocation(processing_tenant, monkeypatch):
    db = await get_database()
    agent_ids = [str(uuid4()) for _ in range(50)]
    tool_id, skill_id = uuid4(), uuid4()
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(
                    id=agent_id,
                    name="MainAgent" if index == 0 else f"CatalogAgent{index}",
                    is_system_agent=index == 0,
                    retrieval_mode=("automatic", "tool_calls", "both")[index % 3],
                    description=f"Catalog description {index}",
                    extra_metadata={
                        "label": f"Catalog Label {index}",
                        "mention_type_keys": [],
                        "irrelevant_payload": "x" * 90000,
                    },
                    additional_context={"irrelevant_payload": "y" * 90000},
                )
                for index, agent_id in enumerate(agent_ids)
            ]
        )
        session.add(ToolModel(id=tool_id, name="catalog_read_tool", description="Catalog fixture", source="custom"))
        session.add(SkillModel(id=skill_id, name="catalog_read_skill", description="Catalog fixture", body="Skill"))
        await session.flush()
        session.add_all([AgentTools(agent_id=agent_id, tool_id=tool_id) for agent_id in agent_ids])
        session.add_all([AgentSkills(agent_id=agent_id, skill_id=skill_id) for agent_id in agent_ids])
        session.add_all([AgentSubagents(parent_id=agent_ids[0], child_id=agent_id) for agent_id in agent_ids[1:]])
        await session.commit()

    # The first read bootstraps the tenant through the registry, once; this
    # fixture owns the catalog rows, so convergence itself is stubbed.
    bootstraps = []

    async def converged(_db):
        bootstraps.append(1)
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", converged)
    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"auth0|catalog-{uuid4()}", tenant_name=processing_tenant)

    async def forbidden_runtime(*_args, **_kwargs):
        raise AssertionError("Metadata listing constructed an executable graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden_runtime)
    statements, checkouts, opens = [], [], []
    statement_parameters = {}
    engine = db.engine.sync_engine

    def query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)
        statement_parameters[statement] = _params

    def checkout(*_args):
        checkouts.append(1)

    def connect(*_args):
        opens.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    event.listen(engine, "connect", connect)
    try:
        for count in (1, 10, 50):
            async with db.async_session_factory() as session:
                await session.execute(
                    text("UPDATE agents SET is_active = (id = ANY(:ids))"), {"ids": agent_ids[:count]}
                )
                await session.commit()
            statements.clear()
            checkouts.clear()
            opens.clear()
            if not bootstraps:
                await _list_agents(principal)
                statements.clear()
                checkouts.clear()
                opens.clear()
            payload = await _list_agents(principal)
            assert bootstraps == [1]
            assert {agent["id"] for agent in payload} == set(agent_ids[:count])
            assert {agent["id"]: agent["retrieval_mode"] for agent in payload} == {
                ident: ("automatic", "tool_calls", "both")[index % 3] for index, ident in enumerate(agent_ids[:count])
            }
            assert len(statements) == 3
            assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
            assert len(checkouts) == 2
            assert opens == []
            main = next(agent for agent in payload if agent["id"] == agent_ids[0])
            assert main["role"] == "agent"
            assert main["display_name"] == "Catalog Label 0 Agent"
            assert main["sub_agent_count"] == count - 1
            assert main["tool_count"] == main["skill_count"] == 1
            assert main["prompt_chips"] == [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS]
            assert engine.pool.checkedout() == 0

            # Disabled agents retain assignments for re-enablement. They must
            # not enlarge the inputs aggregated for the visible catalog.
            projection = next(sql for sql in statements if "AS tool_rows" in sql and "LEFT JOIN" in sql)
            async with db.async_session_factory() as session:
                connection = await session.connection()
                plan = (
                    await connection.exec_driver_sql(
                        "EXPLAIN (ANALYZE, FORMAT JSON) " + projection, statement_parameters[projection]
                    )
                ).scalar_one()

            def plan_nodes(node):
                yield node
                for child in node.get("Plans", []):
                    yield from plan_nodes(child)

            aggregates = {
                tuple(node.get("Group Key", [])): node for node in plan_nodes(plan[0]["Plan"]) if node.get("Group Key")
            }
            for assignment_key in ("at.agent_id", "sk.agent_id"):
                inputs = aggregates[(assignment_key,)]["Plans"][0]
                assert inputs["Actual Rows"] * inputs["Actual Loops"] == count
            assert engine.pool.checkedout() == 0

            statements.clear()
            checkouts.clear()
            children = await agents._list_sub_agents(SimpleNamespace(id=agent_ids[0]), principal, False, None)
            assert {child.id for child in children} == set(agent_ids[1:count])
            assert all(child.tool_count == 1 and child.skill_count == 1 for child in children)
            main_ref = agents.ResourceAgentRef(id=agent_ids[0], name="MainAgent")
            assert all(child.agents == [main_ref] for child in children)
            assert len(statements) <= 8
            assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
            assert len(checkouts) == 2
            assert engine.pool.checkedout() == 0

            statements.clear()
            checkouts.clear()
            [list_assigned_mention_types] = [
                route.endpoint
                for route in mention_types.router.routes
                if getattr(route, "name", None) == "list_agent_mention_types"
            ]
            assigned = await list_assigned_mention_types(
                request=None, agent_id=agent_ids[0], current_user=principal, include_unavailable=False
            )
            assert assigned == []
            assert len(statements) == 4
            assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
            assert len(checkouts) == 1
            assert opens == []
            assert engine.pool.checkedout() == 0

        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET available = false WHERE id = :id"), {"id": tool_id})
            await session.commit()
        assert all(agent["tool_count"] == 0 for agent in await _list_agents(principal))

        # User-created agents have no decorator defaults to merge. Their
        # explicit choices and framework defaults must both survive listing.
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE agents SET llm_config = CAST(:llm AS json), prompt_chips = '[]'::jsonb, "
                    "memory_policy = CAST(:memory AS jsonb), kb_retrieval_options = CAST(:kb_options AS jsonb) "
                    "WHERE id = :id"
                ),
                {
                    "id": agent_ids[1],
                    "llm": json.dumps({"temperature": 0.1}),
                    "memory": json.dumps({"include_agent_core": False}),
                    "kb_options": json.dumps({"limit": 7}),
                },
            )
            await session.commit()
        custom = next(agent for agent in await _list_agents(principal) if agent["id"] == agent_ids[1])
        assert custom["llm_config"]["temperature"] == 0.1
        assert "model" not in custom["llm_config"]
        assert custom["memory_policy"]["include_agent_core"] is False
        assert custom["memory_policy"]["include_user_core"] is True
        assert custom["kb_retrieval_options"]["limit"] == 7
        assert custom["prompt_chips"] == []
        assert custom["prompt_chips_source"] == "agent_override"

        # Child availability still applies after the set-based projection. It
        # must not turn the assigned-child count into an unconditional count.
        from framework.services import agent_catalog_service

        async def available_child(name, *, parent_agent_name):
            assert parent_agent_name == "MainAgent"
            return name != "CatalogAgent1"

        with monkeypatch.context() as patch:
            patch.setattr(agent_catalog_service, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
            patch.setattr(agent_catalog_service, "agent_available_for_integrations", available_child)
            gated = await _list_agents(principal)
            assert next(agent for agent in gated if agent["id"] == agent_ids[0])["sub_agent_count"] == 48

        # Metadata validation must retain the execution boundary's fail-closed
        # treatment of invalid optional and required configurations.
        # A falsy non-object document is an agent without metadata, as on the base mapper
        # (test_agent_list_reads_falsy_non_object_metadata_as_empty); it is not an invalid policy.
        for invalid_metadata in ({"require_approval": "invalid"}, {"require_approval": None}):
            async with db.async_session_factory() as session:
                await session.execute(
                    text("UPDATE agents SET extra_metadata = CAST(:policy AS json) WHERE id = :id"),
                    {"id": agent_ids[-1], "policy": json.dumps(invalid_metadata)},
                )
                await session.commit()
            assert agent_ids[-1] not in {agent["id"] for agent in await _list_agents(principal)}
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE agents SET is_active = false WHERE id = :id"), {"id": agent_ids[0]})
            await session.commit()
        with pytest.raises(AgentRegistryUnavailable, match="missing or inactive"):
            await _list_agents(principal)
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
        event.remove(engine, "connect", connect)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": agent_ids})
            await session.execute(text("DELETE FROM tools WHERE id = :id"), {"id": tool_id})
            await session.execute(text("DELETE FROM skills WHERE id = :id"), {"id": skill_id})
            await session.commit()


async def test_agent_list_skips_only_the_agent_with_a_malformed_authority_row(processing_tenant, monkeypatch):
    db = await get_database()
    main_id, healthy_id, broken_id, tool_id = (str(uuid4()) for _ in range(4))
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_active = false"))
        session.add_all(
            [
                Agent(id=main_id, name="MainAgent", is_system_agent=True, description="main"),
                Agent(id=healthy_id, name="AuthorityHealthyAgent", is_system_agent=False, description="healthy"),
                Agent(id=broken_id, name="AuthorityBrokenAgent", is_system_agent=False, description="broken"),
            ]
        )
        session.add(ToolModel(id=tool_id, name="authority_fixture_tool", description="fixture", source="custom"))
        await session.flush()
        session.add(AgentTools(agent_id=broken_id, tool_id=tool_id))
        await session.execute(text("UPDATE tools SET configuration = '[]'::jsonb WHERE id = :id"), {"id": tool_id})
        await session.commit()

    async def converged(_db):
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", converged)
    registry = DatabaseBackedRegistry()
    await registry.ensure_tenant_ready()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"auth0|catalog-{uuid4()}", tenant_name=processing_tenant)
    checkouts = []

    def checkout(*_args):
        checkouts.append(1)

    engine = db.engine.sync_engine
    event.listen(engine, "checkout", checkout)
    try:
        payload = await _list_agents(principal)
        assert {agent["id"] for agent in payload} == {main_id, healthy_id}
        assert len(checkouts) == 2
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [main_id, healthy_id, broken_id]}
            )
            await session.execute(text("DELETE FROM tools WHERE id = :id"), {"id": tool_id})
            await session.commit()


async def test_agent_list_tolerates_escapes_only_the_json_type_accepts(processing_tenant, monkeypatch):
    db = await get_database()
    main_id, note_id, color_id, surrogate_id = (str(uuid4()) for _ in range(4))
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_active = false"))
        session.add_all(
            [
                Agent(id=main_id, name="MainAgent", is_system_agent=True, description="main"),
                # json.dumps stores NUL and lone surrogates as escapes: legal for
                # the json column, rejected by jsonb and by json_each / ->.
                Agent(
                    id=note_id,
                    name="EscapeNoteAgent",
                    is_system_agent=False,
                    extra_metadata={"label": "Note", "note": "a\x00b"},
                ),
                Agent(
                    id=color_id, name="EscapeColorAgent", is_system_agent=False, extra_metadata={"icon_color": "b\x00"}
                ),
                Agent(
                    id=surrogate_id,
                    name="EscapeSurrogateAgent",
                    is_system_agent=False,
                    extra_metadata={"label": "Surrogate", "note": "\ud800"},
                ),
            ]
        )
        await session.commit()

    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"auth0|catalog-{uuid4()}", tenant_name=processing_tenant)
    try:
        payload = {agent["id"]: agent for agent in await _list_agents(principal)}
        assert set(payload) == {main_id, note_id, color_id, surrogate_id}
        assert payload[note_id]["display_name"] == "Note Agent"
        assert payload[color_id]["icon_color"] == "b\x00"
        assert payload[surrogate_id]["display_name"] == "Surrogate Agent"
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [main_id, note_id, color_id, surrogate_id]}
            )
            await session.commit()


@pytest.mark.parametrize("main_metadata", [{"label": "Main"}, []])
async def test_agent_list_reads_falsy_non_object_metadata_as_empty(processing_tenant, monkeypatch, main_metadata):
    db = await get_database()
    falsy = {"List": [], "False": False, "Zero": 0, "Text": ""}
    main_id = str(uuid4())
    ids = {name: str(uuid4()) for name in falsy}
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_active = false"))
        session.add(Agent(id=main_id, name="MainAgent", is_system_agent=True, extra_metadata=main_metadata))
        session.add_all(
            Agent(id=ids[name], name=f"FalsyMetadata{name}Agent", is_system_agent=False, extra_metadata=value)
            for name, value in falsy.items()
        )
        await session.commit()

    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"auth0|catalog-{uuid4()}", tenant_name=processing_tenant)
    try:
        payload = await _list_agents(principal)
        assert {agent["id"] for agent in payload} == {main_id, *ids.values()}
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [main_id, *ids.values()]})
            await session.commit()


async def test_agent_list_skips_only_the_parent_of_a_child_with_malformed_metadata(processing_tenant, monkeypatch):
    db = await get_database()
    main_id, parent_id, child_id = (str(uuid4()) for _ in range(3))
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_active = false"))
        session.add_all(
            [
                Agent(id=main_id, name="MainAgent", is_system_agent=True, description="main"),
                Agent(id=parent_id, name="AuthorityParentAgent", is_system_agent=False, description="parent"),
                # Listed itself as an agent without metadata, but not a valid
                # sub-agent authority row for its parent.
                Agent(id=child_id, name="AuthorityChildAgent", is_system_agent=False, extra_metadata=[]),
            ]
        )
        await session.flush()
        session.add(AgentSubagents(parent_id=parent_id, child_id=child_id))
        await session.commit()

    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"auth0|catalog-{uuid4()}", tenant_name=processing_tenant)
    try:
        payload = await _list_agents(principal)
        assert {agent["id"] for agent in payload} == {main_id, child_id}
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [main_id, parent_id, child_id]}
            )
            await session.commit()


@pytest.mark.parametrize(
    "column,value", [("llm_config", {"temperature": "invalid"}), ("memory_policy", []), ("additional_context", [])]
)
async def test_agent_list_rejects_invalid_stored_config(processing_tenant, monkeypatch, column, value):
    db = await get_database()
    main_id, broken_id = (str(uuid4()) for _ in range(2))
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_active = false"))
        session.add_all(
            [
                Agent(id=main_id, name="MainAgent", is_system_agent=True),
                Agent(id=broken_id, name="InvalidScalarAgent", is_system_agent=False),
            ]
        )
        await session.flush()
        assert column in {"llm_config", "memory_policy", "additional_context"}
        await session.execute(
            text(f"UPDATE agents SET {column} = CAST(:value AS json) WHERE id = :id"),
            {"value": json.dumps(value), "id": broken_id},
        )
        await session.commit()
    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"auth0|catalog-{uuid4()}", tenant_name=processing_tenant)
    try:
        with pytest.raises(ValueError):
            await _list_agents(principal)
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [main_id, broken_id]})
            await session.commit()


async def test_catalog_counts_follow_exposure_mcp_status_and_fresh_assignment_changes(processing_tenant, monkeypatch):
    from framework.extensions.contributions import extension_contribution_registry

    db = await get_database()
    main_id = str(uuid4())
    tool_ids = [uuid4() for _ in range(3)]
    server_id = str(uuid4())
    config = {
        "mcp": {
            "server_id": server_id,
            "remote_tool_name": "remote_read",
            "input_schema": {"type": "object", "properties": {}},
            "tool_digest": "a" * 64,
            "credential_scope_policy": "tenant_required",
            "catalog_status": "unavailable",
        }
    }
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_active = false"))
        session.add(Agent(id=main_id, name="MainAgent", is_system_agent=True))
        session.add_all(
            [
                ToolModel(id=tool_ids[0], name="catalog_visible_read", description="visible", source="custom"),
                ToolModel(id=tool_ids[1], name="catalog_hidden_read", description="hidden", source="custom"),
                ToolModel(
                    id=tool_ids[2],
                    name="catalog_remote_read",
                    description="remote",
                    source="mcp_server",
                    configuration=config,
                ),
            ]
        )
        await session.flush()
        session.add_all([AgentTools(agent_id=main_id, tool_id=ident) for ident in tool_ids])
        await session.commit()
    monkeypatch.setattr(
        extension_contribution_registry, "hidden_catalog_tool_names", lambda: frozenset({"catalog_hidden_read"})
    )
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    registry = DatabaseBackedRegistry()
    principal = authenticated_principal_fixture(user_id=f"catalog-{uuid4()}", tenant_name=processing_tenant)
    try:
        assert [(x["id"], x["tool_count"]) for x in await _list_agents(principal)] == [(main_id, 1)]
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE tools SET configuration = jsonb_set(configuration, '{mcp,catalog_status}', '\"active\"') "
                    "WHERE id = :id"
                ),
                {"id": tool_ids[2]},
            )
            await session.commit()
        assert [(x["id"], x["tool_count"]) for x in await _list_agents(principal)] == [(main_id, 2)]
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agent_tools SET is_active = false WHERE agent_id = :agent AND tool_id = :tool"),
                {"agent": main_id, "tool": tool_ids[0]},
            )
            await session.commit()
        assert [(x["id"], x["tool_count"]) for x in await _list_agents(principal)] == [(main_id, 1)]
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE tools SET configuration = "
                    "jsonb_set(configuration, '{mcp,credential_scope_policy}', CAST(:policy AS jsonb)) "
                    "WHERE id = :tool"
                ),
                {"tool": tool_ids[2], "policy": json.dumps("invalid")},
            )
            await session.commit()
        with pytest.raises(AgentRegistryUnavailable, match="Required main agent"):
            await _list_agents(principal)
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": main_id})
            await session.execute(text("DELETE FROM tools WHERE id = ANY(:ids)"), {"ids": tool_ids})
            await session.commit()


async def test_catalog_uses_one_committed_snapshot_and_next_request_sees_updates(processing_tenant, monkeypatch):
    from framework.services import agent_catalog_service
    from framework.services.tenant_config_service import set_agent_display_name_override

    db = await get_database()
    main_id = str(uuid4())
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_active = false"))
        session.add(Agent(id=main_id, name="MainAgent", is_system_agent=True, retrieval_mode="automatic"))
        await session.commit()
    await set_agent_display_name_override("MainAgent", "Before snapshot", updated_by="catalog-snapshot-fixture")
    original = agent_catalog_service.get_agent_display_name_overrides
    committed = False

    async def commit_between_reads(*, session):
        nonlocal committed
        if not committed:
            async with db.async_session_factory() as writer:
                await writer.execute(
                    text("UPDATE agents SET retrieval_mode = 'tool_calls' WHERE id = :id"), {"id": main_id}
                )
                await writer.execute(
                    text(
                        "UPDATE tenant_config SET agent_display_names = "
                        "jsonb_build_object('MainAgent', 'After snapshot')"
                    )
                )
                await writer.commit()
            committed = True
        return await original(session=session)

    monkeypatch.setattr(agent_catalog_service, "get_agent_display_name_overrides", commit_between_reads)
    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"catalog-{uuid4()}", tenant_name=processing_tenant)
    try:
        (before,) = await _list_agents(principal)
        assert (before["retrieval_mode"], before["display_name"]) == ("automatic", "Before snapshot")
        (after,) = await _list_agents(principal)
        assert (after["retrieval_mode"], after["display_name"]) == ("tool_calls", "After snapshot")
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        await set_agent_display_name_override("MainAgent", None, updated_by="catalog-snapshot-fixture")
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": main_id})
            await session.commit()


@pytest.mark.parametrize("count", [1, 50])
async def test_catalog_integration_status_is_shared_outside_the_metadata_lease(processing_tenant, monkeypatch, count):
    from dataclasses import replace

    from framework.context.tool_context import current_request_cache
    from framework.integrations import availability
    from framework.integrations.manifests import IntegrationAgentBinding
    from framework.services import agent_catalog_service

    db = await get_database()
    main_id = str(uuid4())
    child_ids = [str(uuid4()) for _ in range(count)]
    child_names = [f"IntegrationCatalogChild{i}" for i in range(count)]
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_active = false"))
        session.add(Agent(id=main_id, name="MainAgent", is_system_agent=True))
        session.add_all(
            [
                Agent(id=ident, name=name, is_system_agent=False)
                for ident, name in zip(child_ids, child_names, strict=True)
            ]
        )
        await session.flush()
        session.add_all([AgentSubagents(parent_id=main_id, child_id=ident) for ident in child_ids])
        await session.commit()
    spec = availability.INTEGRATION_SPECS["perplexity"]
    monkeypatch.setattr(
        availability,
        "INTEGRATION_SPECS",
        {
            **availability.INTEGRATION_SPECS,
            "perplexity": replace(
                spec,
                agent_bindings=tuple(
                    IntegrationAgentBinding(agent_name=name, binding_type="sub_agent", parent_agent_name="MainAgent")
                    for name in child_names
                ),
            ),
        },
    )
    monkeypatch.setenv("PERPLEXITY_API_KEY", "fixture-only-not-a-provider-key")
    await converge_platform_keys(processing_tenant)
    monkeypatch.setattr(agent_catalog_service, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id=f"catalog-{uuid4()}", tenant_name=processing_tenant)
    engine = db.engine.sync_engine
    statements, checkouts = [], []

    def query(_conn, _cursor, statement, _params, _context, _many):
        if "FROM connections" in statement:
            assert engine.pool.checkedout() == 1, "Metadata lease must be returned before integration enrichment"
        statements.append(statement)

    def checkout(*_args):
        checkouts.append(1)

    # Registry/bootstrap work is a separate cold path; match the warmed HTTP
    # measurements while giving each measured request a fresh availability cache.
    await registry.ensure_tenant_ready()
    token = current_request_cache.set({})
    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        payload = await _list_agents(principal)
        assert {agent["id"] for agent in payload} == {main_id, *child_ids}
        main = next(agent for agent in payload if agent["id"] == main_id)
        assert main["sub_agent_count"] == count
        assert len(statements) == 4
        assert sum("FROM connections" in statement for statement in statements) == 1
        assert len(checkouts) == 3
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
        current_request_cache.reset(token)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [main_id, *child_ids]})
            await session.commit()
