"""Database-backed regression tests for the sub-agent handoff review fixes.

These exercise real save round-trips through the sub-agents service and the
management config route:

* Unavailable-but-assigned artifacts and disabled-but-assigned skills must survive a hydrate -> save round
  trip (catalog availability is runtime visibility, not referential
  integrity), while genuinely missing/inactive ids still fail loudly.
* MainAgent cannot be reparented through the ``parent_ids``-only path, but a
  non-MainAgent system sub-agent still can.
* The management config route rejects edits to system sub-agents while leaving
  MainAgent and regular user agents editable.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import text

from app.endpoints import management
from app.endpoints.shared import AgentConfigUpdate
from config.settings import MAIN_AGENT_NAME
from framework.database.connection import get_current_tenant, get_database, set_current_tenant
from framework.database.migration_models import Agent, ArtifactModel, SkillModel, ToolModel
from framework.extensions import register_catalog_exposure_policy
from framework.extensions.contributions import extension_contribution_registry
from framework.services.subagent_service import (
    InvalidToolAssignmentsError,
    SubAgentService,
    validate_artifact_ids,
    validate_skill_ids,
    validate_tool_ids,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
    pytest.mark.skipif(not os.getenv("TENANT"), reason="TENANT required"),
]


@pytest.fixture(autouse=True)
def _tenant_context():
    previous = get_current_tenant()
    set_current_tenant(os.environ["TENANT"])
    try:
        yield
    finally:
        set_current_tenant(previous)


async def _catalog_skill_and_artifact(db, suffix: str) -> tuple[str, str]:
    skill_id = uuid4()
    artifact_id = uuid4()
    async with db.async_session_factory() as session:
        session.add(
            SkillModel(
                id=skill_id,
                name=f"handoff_skill_{suffix}",
                description="Handoff round-trip skill probe",
                enabled=True,
                is_active=True,
            )
        )
        session.add(
            ArtifactModel(
                id=artifact_id,
                name=f"handoff_artifact_{suffix}",
                description="Handoff round-trip artifact probe",
                label="Handoff Probe",
                available=True,
                is_active=True,
            )
        )
        await session.commit()
    return str(skill_id), str(artifact_id)


async def _set_catalog_enabled(db, *, skill_id: str, artifact_id: str, enabled: bool) -> None:
    async with db.async_session_factory() as session:
        await session.execute(
            text("UPDATE skills SET enabled = :enabled WHERE id = CAST(:id AS uuid)"),
            {"enabled": enabled, "id": skill_id},
        )
        await session.execute(
            text("UPDATE artifacts SET available = :available WHERE id = CAST(:id AS uuid)"),
            {"available": enabled, "id": artifact_id},
        )
        await session.commit()


async def _delete_agents(db, agent_ids: list[str]) -> None:
    async with db.async_session_factory() as session:
        await session.execute(
            text("DELETE FROM agents WHERE id = ANY(CAST(:ids AS text[]))"),
            {"ids": agent_ids},
        )
        await session.commit()


async def _delete_catalog(db, *, skill_id: str, artifact_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": skill_id})
        await session.execute(text("DELETE FROM artifacts WHERE id = CAST(:id AS uuid)"), {"id": artifact_id})
        await session.commit()


async def _active_tool_ids(db, agent_id: str) -> list[str]:
    async with db.async_session_factory() as session:
        rows = await session.execute(
            text(
                """
                SELECT tool_id::text FROM agent_tools
                WHERE agent_id = :agent_id AND is_active = true
                ORDER BY tool_id
                """
            ),
            {"agent_id": agent_id},
        )
    return list(rows.scalars())


async def test_disabled_skill_and_artifact_round_trip_through_subagent_update() -> None:
    db = await get_database()
    suffix = uuid4().hex[:12]
    parent_id = f"handoff-parent-{suffix}"
    child_id = f"handoff-child-{suffix}"
    skill_id, artifact_id = await _catalog_skill_and_artifact(db, suffix)

    try:
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Agent(
                        id=parent_id,
                        name=f"HandoffParent{suffix}",
                        description="Parent for handoff round-trip",
                        is_system_agent=False,
                        is_active=True,
                    ),
                    Agent(
                        id=child_id,
                        name=f"HandoffChild{suffix}",
                        description="Child hydrated with a skill and an artifact",
                        is_system_agent=False,
                        is_active=True,
                    ),
                ]
            )
            await session.flush()
            await session.execute(
                text("INSERT INTO agent_subagents (parent_id, child_id, is_active) VALUES (:p, :c, true)"),
                {"p": parent_id, "c": child_id},
            )
            await session.commit()

        # Hydrate the sub-agent with a skill and an artifact while both are enabled.
        await db.update_agent_configuration(child_id, {}, skill_ids=[skill_id], artifact_ids=[artifact_id])

        # Admin disables the catalog rows while they remain assigned.
        await _set_catalog_enabled(db, skill_id=skill_id, artifact_id=artifact_id, enabled=False)

        # The SPA re-submits the exact hydrated snapshot; the round-trip must succeed.
        await SubAgentService.update_sub_agent(
            agent_id=child_id,
            updates={"skill_ids": [skill_id], "artifact_ids": [artifact_id]},
            parent_agent_id=parent_id,
        )

        assert await db.get_skills(child_id) == [skill_id]
        assert await db.get_artifacts(child_id) == [artifact_id]

        # A genuinely nonexistent id still fails loudly.
        with pytest.raises(ValueError, match="not found or inactive"):
            await SubAgentService.update_sub_agent(
                agent_id=child_id,
                updates={"skill_ids": [str(uuid4())]},
                parent_agent_id=parent_id,
            )
    finally:
        await _delete_agents(db, [parent_id, child_id])
        await _delete_catalog(db, skill_id=skill_id, artifact_id=artifact_id)


async def test_visible_only_resource_updates_preserve_hidden_assignments_and_reject_new_ones() -> None:
    db = await get_database()
    suffix = uuid4().hex[:12]
    agent_id = f"catalog-policy-agent-{suffix}"
    other_agent_id = f"catalog-policy-other-{suffix}"
    visible_tool_id = uuid4()
    hidden_tool_id = uuid4()
    visible_artifact_id = uuid4()
    hidden_artifact_id = uuid4()
    visible_tool_name = f"visible_tool_{suffix}"
    hidden_tool_name = f"hidden_tool_{suffix}"
    visible_artifact_name = f"visible_artifact_{suffix}"
    hidden_artifact_name = f"hidden_artifact_{suffix}"
    policy_snapshot = extension_contribution_registry.snapshot()

    try:
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Agent(id=agent_id, name=f"CatalogPolicyAgent{suffix}", is_system_agent=False, is_active=True),
                    Agent(
                        id=other_agent_id,
                        name=f"CatalogPolicyOther{suffix}",
                        is_system_agent=False,
                        is_active=True,
                    ),
                    ToolModel(
                        id=visible_tool_id,
                        name=visible_tool_name,
                        description="Visible tool",
                        source="custom",
                        is_active=True,
                    ),
                    ToolModel(
                        id=hidden_tool_id,
                        name=hidden_tool_name,
                        description="Hidden tool",
                        source="custom",
                        is_active=True,
                    ),
                    ArtifactModel(
                        id=visible_artifact_id,
                        name=visible_artifact_name,
                        description="Visible artifact",
                        label="Visible artifact",
                        available=True,
                        is_active=True,
                    ),
                    ArtifactModel(
                        id=hidden_artifact_id,
                        name=hidden_artifact_name,
                        description="Hidden artifact",
                        label="Hidden artifact",
                        available=True,
                        is_active=True,
                    ),
                ]
            )
            await session.commit()

        await db.update_agent_configuration(
            agent_id,
            {},
            tool_ids=[str(visible_tool_id), str(hidden_tool_id)],
            artifact_ids=[str(visible_artifact_id), str(hidden_artifact_id)],
        )
        register_catalog_exposure_policy(
            "test.catalog",
            hidden_tools={hidden_tool_name},
            hidden_artifacts={hidden_artifact_name},
        )

        await SubAgentService.update_sub_agent(
            agent_id=agent_id,
            updates={
                "tool_ids": [str(visible_tool_id)],
                "artifact_ids": [str(visible_artifact_id)],
            },
        )
        assert set(await _active_tool_ids(db, agent_id)) >= {str(visible_tool_id), str(hidden_tool_id)}
        assert set(await db.get_artifacts(agent_id)) == {str(visible_artifact_id), str(hidden_artifact_id)}

        with pytest.raises(InvalidToolAssignmentsError, match="not found or inactive"):
            await validate_tool_ids(db, [str(hidden_tool_id)], agent_id=other_agent_id)
        with pytest.raises(ValueError, match="not found, inactive, or unavailable"):
            await validate_artifact_ids(db, [str(hidden_artifact_id)], agent_id=other_agent_id)

        await SubAgentService.update_sub_agent(
            agent_id=agent_id,
            updates={"tool_ids": [], "artifact_ids": []},
        )
        active_tool_ids = await _active_tool_ids(db, agent_id)
        assert str(hidden_tool_id) in active_tool_ids
        assert str(visible_tool_id) not in active_tool_ids
        assert await db.get_artifacts(agent_id) == [str(hidden_artifact_id)]
    finally:
        extension_contribution_registry.restore(policy_snapshot)
        await _delete_agents(db, [agent_id, other_agent_id])
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM tools WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": [str(visible_tool_id), str(hidden_tool_id)]},
            )
            await session.execute(
                text("DELETE FROM artifacts WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": [str(visible_artifact_id), str(hidden_artifact_id)]},
            )
            await session.commit()


async def test_inactive_hidden_tool_assignment_cannot_be_reactivated() -> None:
    db = await get_database()
    suffix = uuid4().hex[:12]
    agent_id = f"inactive-hidden-agent-{suffix}"
    hidden_tool_id = uuid4()
    hidden_tool_name = f"inactive_hidden_tool_{suffix}"
    policy_snapshot = extension_contribution_registry.snapshot()

    try:
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Agent(id=agent_id, name=f"InactiveHiddenAgent{suffix}", is_system_agent=False, is_active=True),
                    ToolModel(
                        id=hidden_tool_id,
                        name=hidden_tool_name,
                        description="Historically assigned hidden tool",
                        source="custom",
                        is_active=True,
                    ),
                ]
            )
            await session.commit()

        await db.update_agent_configuration(agent_id, {}, tool_ids=[str(hidden_tool_id)])
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agent_tools SET is_active = false WHERE agent_id = :agent_id AND tool_id = :tool_id"),
                {"agent_id": agent_id, "tool_id": hidden_tool_id},
            )
            await session.commit()

        register_catalog_exposure_policy("test.catalog", hidden_tools={hidden_tool_name})

        with pytest.raises(InvalidToolAssignmentsError, match="not found or inactive"):
            await validate_tool_ids(db, [str(hidden_tool_id)], agent_id=agent_id)
        assert str(hidden_tool_id) not in await _active_tool_ids(db, agent_id)
    finally:
        extension_contribution_registry.restore(policy_snapshot)
        await _delete_agents(db, [agent_id])
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM tools WHERE id = :tool_id"), {"tool_id": hidden_tool_id})
            await session.commit()


async def test_disabled_catalog_ids_validate_for_management_config_route() -> None:
    """The management config route shares the sub-agent write validators.

    A disabled-but-active catalog row must pass validation (so a hydrate->save
    round-trip through ``PATCH /agent/{id}/config`` succeeds), while a missing
    id is rejected with the same loud error the sub-agents route raises.
    """
    db = await get_database()
    suffix = uuid4().hex[:12]
    skill_id, artifact_id = await _catalog_skill_and_artifact(db, suffix)

    try:
        await _set_catalog_enabled(db, skill_id=skill_id, artifact_id=artifact_id, enabled=False)

        assert await validate_skill_ids(db, [skill_id]) == [skill_id]
        with pytest.raises(ValueError, match="unavailable"):
            await validate_artifact_ids(db, [artifact_id])

        with pytest.raises(ValueError, match="not found or inactive"):
            await validate_skill_ids(db, [str(uuid4())])
    finally:
        await _delete_catalog(db, skill_id=skill_id, artifact_id=artifact_id)


async def test_management_config_round_trip_persists_disabled_assignments(monkeypatch: pytest.MonkeyPatch) -> None:
    """Full management route: guard + validators + persistence for a regular agent.

    The response-assembly tail (runtime agent registry + response model) is
    unrelated to the fixes and requires a bootstrapped registry, so it is
    stubbed; the guard, the shared validators, and the DB write all run for real.
    """
    db = await get_database()
    suffix = uuid4().hex[:12]
    agent_id = f"handoff-mgmt-{suffix}"
    skill_id, artifact_id = await _catalog_skill_and_artifact(db, suffix)

    async def _fake_load(_db, _agent_id):
        return [], [skill_id], [artifact_id], [], SimpleNamespace(tool_ids=(), tool_count=0)

    async def _fake_get_agent_by_id(_agent_id):
        return SimpleNamespace(name=f"HandoffMgmt{suffix}")

    async def _fake_invalidate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(management, "get_agent_by_id", _fake_get_agent_by_id)
    monkeypatch.setattr(management, "_invalidate_runtime_caches", _fake_invalidate)
    monkeypatch.setattr(management, "_load_agent_resource_assignments", _fake_load)
    monkeypatch.setattr(management, "_resolve_agent_db_id", lambda _agent, fallback: fallback)
    monkeypatch.setattr(management, "_build_agent_config_response", lambda *_args, **_kwargs: SimpleNamespace())

    try:
        async with db.async_session_factory() as session:
            session.add(
                Agent(
                    id=agent_id,
                    name=f"HandoffMgmt{suffix}",
                    description="Regular agent editable through management route",
                    is_system_agent=False,
                    is_active=True,
                )
            )
            await session.commit()

        await db.update_agent_configuration(
            agent_id,
            {},
            skill_ids=[skill_id],
            artifact_ids=[artifact_id],
        )
        await _set_catalog_enabled(db, skill_id=skill_id, artifact_id=artifact_id, enabled=False)

        await management._apply_agent_config_updates(
            agent_id,
            AgentConfigUpdate(skill_ids=[skill_id], artifact_ids=[artifact_id]),
        )

        assert await db.get_skills(agent_id) == [skill_id]
        assert await db.get_artifacts(agent_id) == [artifact_id]

        with pytest.raises(HTTPException) as exc_info:
            await management._apply_agent_config_updates(
                agent_id,
                AgentConfigUpdate(skill_ids=[str(uuid4())]),
            )
        assert exc_info.value.status_code == 422
    finally:
        await _delete_agents(db, [agent_id])
        await _delete_catalog(db, skill_id=skill_id, artifact_id=artifact_id)


async def test_management_config_rejects_system_subagent() -> None:
    db = await get_database()
    suffix = uuid4().hex[:12]
    system_agent_id = f"handoff-system-{suffix}"

    try:
        async with db.async_session_factory() as session:
            session.add(
                Agent(
                    id=system_agent_id,
                    name=f"HandoffSystem{suffix}",
                    description="System sub-agent must not be editable via management route",
                    is_system_agent=True,
                    is_active=True,
                )
            )
            await session.commit()

        with pytest.raises(HTTPException) as exc_info:
            await management._apply_agent_config_updates(
                system_agent_id,
                AgentConfigUpdate(description="attempted system edit"),
            )
        assert exc_info.value.status_code == 403
    finally:
        await _delete_agents(db, [system_agent_id])


async def test_management_config_allows_main_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """MainAgent is is_system_agent=True but must stay editable through this route."""
    db = await get_database()
    main_agent = await db.get_agent_by_name(MAIN_AGENT_NAME) if hasattr(db, "get_agent_by_name") else None
    if main_agent is None:
        async with db.async_session_factory() as session:
            row = (
                await session.execute(
                    text("SELECT id, description FROM agents WHERE name = :name"),
                    {"name": MAIN_AGENT_NAME},
                )
            ).first()
        if row is None:
            pytest.skip("MainAgent not provisioned in this tenant")
        main_agent = SimpleNamespace(id=str(row[0]), description=row[1])

    async def _fake_load(_db, _agent_id):
        return [], [], [], [], SimpleNamespace(tool_ids=(), tool_count=0)

    async def _fake_get_agent_by_id(_agent_id):
        return SimpleNamespace(name=MAIN_AGENT_NAME)

    async def _fake_invalidate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(management, "get_agent_by_id", _fake_get_agent_by_id)
    monkeypatch.setattr(management, "_invalidate_runtime_caches", _fake_invalidate)
    monkeypatch.setattr(management, "_load_agent_resource_assignments", _fake_load)
    monkeypatch.setattr(management, "_resolve_agent_db_id", lambda _agent, fallback: fallback)
    monkeypatch.setattr(management, "_build_agent_config_response", lambda *_args, **_kwargs: SimpleNamespace())

    # Write the current description back unchanged: a real edit through the route
    # that leaves MainAgent's persisted config untouched.
    await management._apply_agent_config_updates(
        main_agent.id,
        AgentConfigUpdate(description=main_agent.description),
    )


async def test_main_agent_cannot_be_reparented() -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                text("SELECT id FROM agents WHERE name = :name"),
                {"name": MAIN_AGENT_NAME},
            )
        ).first()
    if row is None:
        pytest.skip("MainAgent not provisioned in this tenant")
    main_agent_id = str(row[0])

    with pytest.raises(PermissionError, match="MainAgent parent"):
        await SubAgentService.update_sub_agent(
            agent_id=main_agent_id,
            updates={"parent_ids": [str(uuid4())]},
        )


async def test_non_main_system_subagent_can_change_parents() -> None:
    db = await get_database()
    suffix = uuid4().hex[:12]
    child_id = f"handoff-sysreparent-child-{suffix}"
    parent_a_id = f"handoff-sysreparent-a-{suffix}"
    parent_b_id = f"handoff-sysreparent-b-{suffix}"

    try:
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Agent(id=child_id, name=f"HandoffSysChild{suffix}", is_system_agent=True, is_active=True),
                    Agent(id=parent_a_id, name=f"HandoffSysParentA{suffix}", is_system_agent=True, is_active=True),
                    Agent(id=parent_b_id, name=f"HandoffSysParentB{suffix}", is_system_agent=True, is_active=True),
                ]
            )
            await session.flush()
            await session.execute(
                text("INSERT INTO agent_subagents (parent_id, child_id, is_active) VALUES (:p, :c, true)"),
                {"p": parent_a_id, "c": child_id},
            )
            await session.commit()

        await SubAgentService.update_sub_agent(
            agent_id=child_id,
            updates={"parent_ids": [parent_b_id]},
        )

        assert await SubAgentService.list_parent_agent_ids(child_id) == [parent_b_id]
    finally:
        await _delete_agents(db, [child_id, parent_a_id, parent_b_id])
