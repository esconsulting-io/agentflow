"""Resource edits persist complete capabilities and fail atomically when unavailable."""

import os
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text

from framework.artifacts import defaults
from framework.artifacts.defaults import ArtifactDefault
from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, ArtifactModel, GuardrailModel, SkillModel, ToolModel
from framework.database.postgresql import PostgreSQLDatabase
from framework.services.agent_resource_dependencies import AgentResourceSelection
from framework.services.agent_resource_tool_requirements import (
    InvalidToolAssignmentsError,
    _current_resource_ids_in_session,
    attach_agent_resource_with_required_tools,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@pytest.fixture
async def capability(monkeypatch: pytest.MonkeyPatch):
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    agent_id = f"dependency-{suffix}"
    producer_name = f"produce_{suffix}"
    skill_name = f"playbook-{suffix}"
    artifact_name = f"output_{suffix}"
    producer_id, skill_id, artifact_id, shared_id = [str(uuid4()) for _ in range(4)]
    owned_tools = [producer_id]
    async with database.async_session_factory() as session:
        loader_ids = []
        for name in ("load_skill", "load_artifact_spec"):
            tool_id = await session.scalar(text("SELECT id::text FROM tools WHERE name = :name"), {"name": name})
            if tool_id is None:
                tool_id = str(uuid4())
                owned_tools.append(tool_id)
                session.add(
                    ToolModel(id=UUID(tool_id), name=name, description="Capability loader fixture", source="custom")
                )
            loader_ids.append(tool_id)
        session.add_all(
            [
                Agent(id=agent_id, name=f"Dependency{suffix}", is_system_agent=False),
                ToolModel(
                    id=UUID(producer_id), name=producer_name, description="Produces the test artifact", source="custom"
                ),
                SkillModel(
                    id=UUID(skill_id), name=skill_name, description="Authoring playbook", required_tools=[producer_name]
                ),
                SkillModel(
                    id=UUID(shared_id), name=f"shared-{suffix}", description="Independent skill sharing the loader"
                ),
                ArtifactModel(id=UUID(artifact_id), name=artifact_name, label="Test output", description="Test output"),
            ]
        )
        await session.commit()
    monkeypatch.setitem(
        defaults._DEFAULTS,
        artifact_name,
        ArtifactDefault(
            name=artifact_name,
            label="Test output",
            description="Test output",
            body="Test specification",
            icon="sparkles",
            required_tools=(producer_name,),
            required_skills=(skill_name,),
        ),
    )
    fixture = SimpleNamespace(
        db=database,
        agent_id=agent_id,
        producer_id=producer_id,
        skill_id=skill_id,
        artifact_id=artifact_id,
        shared_id=shared_id,
        loader_ids=loader_ids,
        producer_name=producer_name,
    )
    try:
        yield fixture
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            for table, ids in (("skills", [skill_id, shared_id]), ("artifacts", [artifact_id]), ("tools", owned_tools)):
                await session.execute(
                    text(f"DELETE FROM {table} WHERE id::text = ANY(CAST(:ids AS text[]))"), {"ids": ids}
                )
            await session.commit()
        await database.close()


async def _snapshot(fixture) -> AgentResourceSelection:
    async with fixture.db.async_session_factory() as session:
        return AgentResourceSelection(*await _current_resource_ids_in_session(session, fixture.agent_id))


async def test_existing_agent_catalogs_follow_committed_edits_on_warm_workers(capability, monkeypatch) -> None:
    """Adding/removing resources with unchanged tools must reach the next turn, including another worker."""
    import importlib
    from unittest.mock import AsyncMock

    from app.endpoints.shared import invalidate_runtime_caches_after_commit
    from framework.context.tool_context import clear_context, set_tools
    from framework.database.connection import set_current_tenant
    from framework.prompts import block_registry, catalog_block
    from framework.prompts.block_registry import PromptBlockRegistry
    from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
    from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

    tenant = f"catalog-edit-{uuid4().hex}"
    extra_artifact_id, base_kb_id, extra_kb_id = [str(uuid4()) for _ in range(3)]
    extra_name = f"extra_{uuid4().hex}"
    async with capability.db.async_session_factory() as session:
        session.add(ArtifactModel(id=UUID(extra_artifact_id), name=extra_name, label="Extra", description="Extra"))
        await session.execute(
            text(
                "INSERT INTO knowledge_bases (id, name, config, is_public) VALUES "
                "(CAST(:base AS uuid), :base_name, '{}'::jsonb, true), "
                "(CAST(:extra AS uuid), :extra_name, '{}'::jsonb, true)"
            ),
            {"base": base_kb_id, "extra": extra_kb_id, "base_name": f"base-{extra_name}", "extra_name": extra_name},
        )
        await session.commit()

    generations: dict[str, int] = {}

    async def bump(key):
        generations[key] = generations.get(key, 0) + 1
        return generations[key]

    redis = SimpleNamespace(
        incr=AsyncMock(side_effect=bump),
        expire=AsyncMock(),
        mget=AsyncMock(side_effect=lambda keys: [generations.get(key) for key in keys]),
    )
    monkeypatch.setattr("framework.utils.redis_pool.get_shared_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(catalog_block, "get_database", AsyncMock(return_value=capability.db))
    local, replica = PromptBlockRegistry(), PromptBlockRegistry()
    names = ["available_artifacts", "available_skills", "available_knowledge_bases"]
    for name in names:
        importlib.import_module(f"prompts.dynamic.{name}.PROMPT")
    for registry in (local, replica):
        for name in names:
            registry._register(block_registry.prompt_block_registry.get_block(name))
    from scripts.sync_system_catalog import register_runtime_catalog_modules

    register_runtime_catalog_modules()
    monkeypatch.setattr(block_registry, "prompt_block_registry", local)
    noop_registry = SimpleNamespace(invalidate_cache=AsyncMock())
    noop_tools = SimpleNamespace(invalidate_tenant_state=lambda: None)

    async def save(enabled):
        await capability.db.update_agent_configuration(
            capability.agent_id,
            {},
            artifact_ids=[capability.artifact_id, *([extra_artifact_id] if enabled else [])],
            skill_ids=[capability.skill_id, *([capability.shared_id] if enabled else [])],
            kb_ids=[base_kb_id, *([extra_kb_id] if enabled else [])],
        )
        await invalidate_runtime_caches_after_commit(
            capability.agent_id,
            tools=True,
            operation="catalog selection edit",
            tool_state=noop_tools,
            registry_factory=lambda: noop_registry,
        )

    try:
        set_current_tenant(tenant)
        set_full_context_fixture(
            bearer_token=None,
            tenant_id=tenant,
            user_id=canonical_test_user_id("catalog-admin"),
            agent_id=capability.agent_id,
        )
        await save(False)
        authority = await get_active_agent_tool_assignments(capability.db, [capability.agent_id])
        initial_tools = authority[capability.agent_id].tool_names
        set_tools(list(initial_tools))
        for registry in (local, replica):
            blocks = await registry.build_blocks("CatalogAgent", names=names, raise_on_error=True)
            assert set(blocks) == set(names)
            assert f"<name>{extra_name}</name>" not in "\n".join(blocks.values())

        for enabled in (True, False):
            await save(enabled)
            authority = await get_active_agent_tool_assignments(capability.db, [capability.agent_id])
            assert authority[capability.agent_id].tool_names == initial_tools
            for registry in (local, replica):
                blocks = await registry.build_blocks("CatalogAgent", names=names, raise_on_error=True)
                assert (f"<name>{extra_name}</name>" in blocks["available_artifacts"]) is enabled
                assert ("shared-" in blocks["available_skills"]) is enabled
                assert (f"<name>{extra_name}</name>" in blocks["available_knowledge_bases"]) is enabled
        # One prompt broadcast per save, independent of resource count.
        assert generations[f"agentflow:prompt_block_cache:tenant:{tenant}"] == 3
    finally:
        clear_context()
        set_current_tenant(None)
        async with capability.db.async_session_factory() as session:
            await session.execute(text("DELETE FROM artifacts WHERE id = CAST(:id AS uuid)"), {"id": extra_artifact_id})
            await session.execute(
                text("DELETE FROM knowledge_bases WHERE id::text = ANY(CAST(:ids AS text[]))"),
                {"ids": [base_kb_id, extra_kb_id]},
            )
            await session.commit()


@pytest.mark.parametrize("entry", ["artifact", "skill", "tool"])
async def test_adding_and_removing_any_capability_member_persists_the_whole_bundle(capability, entry: str) -> None:
    """An artifact, its producer, and authoring skill cannot become detached by an admin edit."""
    _field, resource_id = {
        "artifact": ("artifact_ids", capability.artifact_id),
        "skill": ("skill_ids", capability.skill_id),
        "tool": ("tool_ids", capability.producer_id),
    }[entry]
    if entry == "tool":
        await capability.db.assign_tool_to_agent(capability.agent_id, resource_id)
    else:
        await attach_agent_resource_with_required_tools(
            capability.db,
            capability.agent_id,
            resource_type=entry,
            resource_id=resource_id,
        )
    assigned = await _snapshot(capability)
    assert set(assigned.tool_ids) == {capability.producer_id, *capability.loader_ids}
    assert assigned.skill_ids == [capability.skill_id]
    assert assigned.artifact_ids == [capability.artifact_id]

    # A global disable must not break the saved bundle on its next settings save.
    async with capability.db.async_session_factory() as session:
        await session.execute(
            text("UPDATE tools SET is_active = false WHERE id::text = :id"), {"id": capability.producer_id}
        )
        await session.commit()
    async with capability.db.async_session_factory() as session:
        await capability.db.replace_agent_assignments_in_session(
            session, capability.agent_id, artifact_ids=assigned.artifact_ids
        )
        await session.commit()
    assert await _snapshot(capability) == assigned
    async with capability.db.async_session_factory() as session:
        await session.execute(
            text("UPDATE tools SET is_active = true WHERE id::text = :id"), {"id": capability.producer_id}
        )
        await session.commit()

    # Another skill still needs load_skill. Removing the bundle must preserve it.
    async with capability.db.async_session_factory() as session:
        await capability.db.replace_agent_assignments_in_session(
            session,
            capability.agent_id,
            skill_ids=[capability.skill_id, capability.shared_id],
        )
        await session.commit()
    if entry == "tool":
        await capability.db.unassign_tool_from_agent(capability.agent_id, capability.producer_id)
    elif entry == "skill":
        await capability.db.unassign_skill(capability.agent_id, capability.skill_id)
    else:
        await capability.db.unassign_artifact(capability.agent_id, capability.artifact_id)
    remaining = await _snapshot(capability)
    assert capability.producer_id not in remaining.tool_ids
    assert capability.loader_ids[0] in remaining.tool_ids
    assert remaining.skill_ids == [capability.shared_id]
    assert remaining.artifact_ids == []


@pytest.mark.parametrize("entry", ["skill", "artifact"])
async def test_single_removal_cannot_break_a_protected_artifact(capability, monkeypatch, entry):
    await attach_agent_resource_with_required_tools(
        capability.db, capability.agent_id, resource_type="artifact", resource_id=capability.artifact_id
    )
    before = await _snapshot(capability)
    monkeypatch.setattr(
        "framework.services.agent_resource_dependencies.is_artifact_exposed_in_catalog", lambda _name: False
    )
    remove = capability.db.unassign_skill if entry == "skill" else capability.db.unassign_artifact
    resource_id = capability.skill_id if entry == "skill" else capability.artifact_id
    with pytest.raises(ValueError, match="Resource is required by protected assignments"):
        await remove(capability.agent_id, resource_id)
    assert await _snapshot(capability) == before


@pytest.mark.parametrize("missing", ["producer", "guardrail"])
async def test_missing_requirement_rolls_back_the_complete_resource_edit(capability, missing: str) -> None:
    missing_guardrail = str(uuid4())
    if missing == "producer":
        async with capability.db.async_session_factory() as session:
            await session.execute(
                text("UPDATE tools SET is_active = false WHERE id::text = :id"), {"id": capability.producer_id}
            )
            await session.commit()
    with pytest.raises(ValueError):
        async with capability.db.async_session_factory() as session:
            await capability.db.update_agent_configuration_in_session(
                session,
                capability.agent_id,
                {"description": "Must roll back"},
                artifact_ids=[capability.artifact_id],
                skill_ids=[capability.shared_id],
                guardrail_ids=[missing_guardrail] if missing == "guardrail" else None,
            )
            await session.commit()
    assert await _snapshot(capability) == AgentResourceSelection([], [], [], [])
    async with capability.db.async_session_factory() as session:
        assert (
            await session.scalar(text("SELECT description FROM agents WHERE id = :id"), {"id": capability.agent_id})
            is None
        )


async def test_resource_edit_round_trips_do_not_grow_with_selection_size(capability) -> None:
    """Resource expansion and approval edits stay bounded and retain unrelated tool settings."""
    statements: list[str] = []

    def record_statement(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    async with capability.db.async_session_factory() as session:
        connection = await session.connection()
        event.listen(connection.sync_connection, "before_cursor_execute", record_statement)
        try:
            await capability.db.replace_agent_assignments_in_session(
                session, capability.agent_id, artifact_ids=[capability.artifact_id]
            )
            single_count = len(statements)
            statements.clear()
            await capability.db.replace_agent_assignments_in_session(
                session,
                capability.agent_id,
                artifact_ids=[capability.artifact_id],
                skill_ids=[capability.skill_id, capability.shared_id],
            )
            assert len(statements) == single_count
            await session.execute(
                text(
                    "UPDATE agent_tools SET config = jsonb_build_object('other_setting', true) "
                    "WHERE agent_id = :id AND tool_id = CAST(:tool_id AS uuid)"
                ),
                {"id": capability.agent_id, "tool_id": capability.producer_id},
            )
            statements.clear()
            await capability.db.replace_agent_assignments_in_session(
                session, capability.agent_id, tool_approval_overrides={capability.producer_id: True}
            )
            single_approval_count = len(statements)
            statements.clear()
            await capability.db.replace_agent_assignments_in_session(
                session,
                capability.agent_id,
                tool_approval_overrides={capability.producer_id: False, **dict.fromkeys(capability.loader_ids, True)},
            )
            assert len(statements) == single_approval_count
            await session.commit()
        finally:
            event.remove(connection.sync_connection, "before_cursor_execute", record_statement)
    assert set((await _snapshot(capability)).skill_ids) == {capability.skill_id, capability.shared_id}
    with pytest.raises(InvalidToolAssignmentsError, match="Active tool assignment"):
        async with capability.db.async_session_factory() as session, session.begin():
            await capability.db.replace_agent_assignments_in_session(
                session,
                capability.agent_id,
                tool_approval_overrides={capability.producer_id: True, str(uuid4()): True},
            )
    async with capability.db.async_session_factory() as session:
        rows = await session.execute(
            text("SELECT tool_id::text AS id, config FROM agent_tools WHERE agent_id = :id AND is_active = true"),
            {"id": capability.agent_id},
        )
        configs = {row.id: row.config for row in rows.all()}
    assert configs[capability.producer_id] == {"other_setting": True, "require_approval": False}
    assert all(configs[tool_id]["require_approval"] is True for tool_id in capability.loader_ids)


async def test_bulk_guardrail_edits_keep_instance_settings_and_bounded_database_round_trips(capability) -> None:
    guardrail_ids = [str(uuid4()) for _ in range(16)]
    async with capability.db.async_session_factory() as session:
        session.add_all(
            GuardrailModel(
                id=UUID(guardrail_id),
                slug=f"bulk_{UUID(guardrail_id).hex}",
                label="Bulk guardrail fixture",
                policy="Catalog policy",
                default_policy="Catalog policy",
                model="openai/gpt-5.4-mini",
                default_model="openai/gpt-5.4-mini",
                replacement_message="Blocked",
                default_replacement_message="Blocked",
                cadence="every_turn",
                default_cadence="every_turn",
            )
            for guardrail_id in guardrail_ids
        )
        await session.commit()
    try:
        async with capability.db.async_session_factory() as session:
            connection = await session.connection()
            statements = []

            def record_statement(_connection, _cursor, statement, _parameters, _context, _many):
                statements.append(statement)

            event.listen(connection.sync_connection, "before_cursor_execute", record_statement)
            try:
                await capability.db._replace_agent_guardrail_assignments_in_session(
                    session, capability.agent_id, guardrail_ids[:1]
                )
                single_count = len(statements)
                original_instance = await session.scalar(
                    text("SELECT instance_id FROM agent_guardrails WHERE agent_id = :id"),
                    {"id": capability.agent_id},
                )
                await session.execute(
                    text("UPDATE agent_guardrails SET policy = 'Agent policy' WHERE agent_id = :id"),
                    {"id": capability.agent_id},
                )
                statements.clear()
                await capability.db._replace_agent_guardrail_assignments_in_session(
                    session, capability.agent_id, guardrail_ids
                )
                assert len(statements) == single_count
                await session.commit()
            finally:
                event.remove(connection.sync_connection, "before_cursor_execute", record_statement)
            rows = (
                await session.execute(
                    text(
                        "SELECT guardrail_id::text AS id, instance_id, policy, is_active "
                        "FROM agent_guardrails WHERE agent_id = :id"
                    ),
                    {"id": capability.agent_id},
                )
            ).all()
            assert {row.id for row in rows if row.is_active} == set(guardrail_ids)
            retained = next(row for row in rows if row.id == guardrail_ids[0])
            assert retained.instance_id == original_instance
            assert retained.policy == "Agent policy"
            await capability.db._replace_agent_guardrail_assignments_in_session(session, capability.agent_id, [])
            await session.commit()
            active_count = await session.scalar(
                text("SELECT count(*) FROM agent_guardrails WHERE agent_id = :id AND is_active = true"),
                {"id": capability.agent_id},
            )
            assert active_count == 0
    finally:
        async with capability.db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agent_guardrails WHERE agent_id = :id AND guardrail_id = ANY(CAST(:ids AS uuid[]))"),
                {"id": capability.agent_id, "ids": guardrail_ids},
            )
            await session.execute(
                text("DELETE FROM guardrails WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": guardrail_ids}
            )
            await session.commit()
