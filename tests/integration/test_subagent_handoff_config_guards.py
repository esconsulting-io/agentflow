"""Database-backed regression tests for the sub-agent handoff review fixes.

These exercise real save round-trips through the sub-agents service and the
management config route:

* Unavailable-but-assigned artifacts and disabled-but-assigned skills must survive a hydrate -> save round
  trip (catalog availability is runtime visibility, not referential
  integrity), while genuinely missing/inactive ids still fail loudly.
* MainAgent cannot be reparented through the ``parent_ids``-only path, but a
  non-MainAgent system sub-agent still can.
* System sub-agents can persist memory preferences across catalog convergence
  while code-managed configuration stays protected.
* The management config route rejects edits to system sub-agents while leaving
  MainAgent and regular user agents editable.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import text

from app.endpoints import management
from app.endpoints.shared import AgentConfigUpdate
from config.settings import DEFAULT_AGENT_LLM_CONFIG
from framework.agents import identity as agent_identity
from framework.agents.agent import Agent as RuntimeAgent
from framework.database.connection import get_database
from framework.database.migration_models import Agent, ArtifactModel, SkillModel, ToolModel
from framework.extensions import register_catalog_exposure_policy
from framework.extensions.contributions import extension_contribution_registry
from framework.models.kb_retrieval_options import KBRetrievalOptions
from framework.models.memory_policy import MemoryPolicy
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
    pytest.mark.usefixtures("processing_tool_catalog"),
]


async def test_tenant_model_opt_in_allows_full_subagent_llm_update_and_default_remains_reasoning_only(
    monkeypatch,
) -> None:
    from framework.agents.agent_factory import AgentFactory

    db = await get_database()
    opted_in_id = str(uuid4())
    opted_out_id = str(uuid4())
    suffix = uuid4().hex
    opted_in_name = f"TenantModelOptIn{suffix}"
    opted_out_name = f"TenantModelOptOut{suffix}"
    monkeypatch.setattr(
        AgentFactory,
        "is_sub_agent",
        classmethod(lambda _cls, name: name in {opted_in_name, opted_out_name}),
    )
    try:
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Agent(
                        id=opted_in_id,
                        name=opted_in_name,
                        is_system_agent=True,
                        llm_config=dict(DEFAULT_AGENT_LLM_CONFIG),
                        extra_metadata={"tenant_configurable_llm": True},
                    ),
                    Agent(
                        id=opted_out_id,
                        name=opted_out_name,
                        is_system_agent=True,
                        llm_config=dict(DEFAULT_AGENT_LLM_CONFIG),
                        extra_metadata={"tenant_configurable_llm": False},
                    ),
                ]
            )
            await session.commit()

        updated = await SubAgentService.update_sub_agent(opted_in_id, {"llm_config": {"temperature": 0.25}})
        assert updated is not None
        assert updated.tenant_configurable_llm is True
        assert updated.llm_config["temperature"] == 0.25

        with pytest.raises(PermissionError, match="code-owned keys cannot be edited: temperature"):
            await SubAgentService.update_sub_agent(opted_out_id, {"llm_config": {"temperature": 0.25}})

        reasoning_update = await SubAgentService.update_sub_agent(
            opted_out_id,
            {"llm_config": {"reasoning": {"mode": "omitted"}}},
        )
        assert reasoning_update is not None
        assert reasoning_update.llm_config["reasoning"] == {"mode": "omitted"}
    finally:
        await _delete_agents(db, [opted_in_id, opted_out_id])


async def test_system_subagent_memory_policy_round_trip_preserves_code_managed_configuration() -> None:
    """Built-in agents can save recall preferences without becoming fully editable."""
    db = await get_database()
    agent_id = str(uuid4())
    agent_name = f"RecallSystemAgent{uuid4().hex}"
    description = "Code-managed description"

    try:
        async with db.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=agent_name, description=description, is_system_agent=True))
            await session.commit()

        for enabled in (True, False):
            policy = MemoryPolicy(
                conversation_auto_recall=enabled,
                conversation_limit=2,
                conversation_max_chars=5000,
                archival_limit=4,
                min_score=0.4,
            )
            kb_options = KBRetrievalOptions(
                limit=3, neighboring_chunks_count=2, query_count=2, search_type="keyword", enable_query_rewrite=True
            )
            await SubAgentService.update_sub_agent(
                agent_id,
                {
                    "memory_policy": policy.model_dump(),
                    "retrieval_mode": "both" if enabled else "tool_calls",
                    "kb_retrieval_options": kb_options.model_dump(),
                },
            )
            await db.upsert_agent({"name": agent_name, "description": description, "is_system_agent": True})

            saved = await db.get_agent(agent_id)
            assert saved is not None
            assert saved.memory_policy == policy
            assert saved.kb_retrieval_options == kb_options
            assert saved.retrieval_mode == ("both" if enabled else "tool_calls")
            assert saved.description == description

        with pytest.raises(PermissionError, match="Cannot edit system agent configuration"):
            await SubAgentService.update_sub_agent(
                agent_id,
                {"memory_policy": MemoryPolicy(conversation_auto_recall=True).model_dump(), "description": "Override"},
            )
        saved = await db.get_agent(agent_id)
        assert saved is not None
        assert saved.memory_policy.conversation_auto_recall is False
        assert saved.description == description
    finally:
        await _delete_agents(db, [agent_id])


async def _catalog_skill_and_artifact(db, suffix: str) -> tuple[str, str]:
    skill_id = uuid4()
    artifact_id = uuid4()
    async with db.async_session_factory() as session:
        session.add(
            SkillModel(
                id=skill_id,
                name=f"handoff_skill_{suffix}",
                description="Handoff round-trip skill probe",
                available=True,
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


async def _set_catalog_available(db, *, skill_id: str, artifact_id: str, available: bool) -> None:
    async with db.async_session_factory() as session:
        await session.execute(
            text("UPDATE skills SET available = :available WHERE id = CAST(:id AS uuid)"),
            {"available": available, "id": skill_id},
        )
        await session.execute(
            text("UPDATE artifacts SET available = :available WHERE id = CAST(:id AS uuid)"),
            {"available": available, "id": artifact_id},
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


async def test_disabled_skill_and_artifact_round_trip_through_subagent_update(processing_tool_catalog) -> None:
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

        # Hydrate the sub-agent with a skill and an artifact while both are available.
        await db.update_agent_configuration(child_id, {}, skill_ids=[skill_id], artifact_ids=[artifact_id])

        # Admin disables the catalog rows while they remain assigned.
        await _set_catalog_available(db, skill_id=skill_id, artifact_id=artifact_id, available=False)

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


async def test_visible_only_resource_updates_preserve_hidden_assignments_and_reject_new_ones(
    processing_tool_catalog,
) -> None:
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
        await _set_catalog_available(db, skill_id=skill_id, artifact_id=artifact_id, available=False)

        assert await validate_skill_ids(db, [skill_id]) == [skill_id]
        with pytest.raises(ValueError, match="unavailable"):
            await validate_artifact_ids(db, [artifact_id])

        with pytest.raises(ValueError, match="not found or inactive"):
            await validate_skill_ids(db, [str(uuid4())])
    finally:
        await _delete_catalog(db, skill_id=skill_id, artifact_id=artifact_id)


async def test_management_config_round_trip_persists_disabled_assignments(
    monkeypatch: pytest.MonkeyPatch, processing_tool_catalog
) -> None:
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
        await _set_catalog_available(db, skill_id=skill_id, artifact_id=artifact_id, available=False)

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


async def test_main_agent_configuration_is_editable_but_parent_assignments_are_protected(monkeypatch) -> None:
    """Own the root-agent identity and prove both persisted edits and forbidden reparenting."""
    db = await get_database()
    agent_id = str(uuid4())
    agent_name = f"HandoffMain{uuid4().hex}"
    monkeypatch.setattr(agent_identity, "MAIN_AGENT_NAME", agent_name)

    async def load_runtime_agent(identifier):
        config = await db.get_agent(identifier)
        assert config is not None
        return RuntimeAgent(config=config)

    monkeypatch.setattr(management, "get_agent_by_id", load_runtime_agent)
    monkeypatch.setattr(management, "_invalidate_runtime_caches", AsyncMock())
    try:
        async with db.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=agent_name, description="Original", is_system_agent=True))
            await session.commit()

        response = await management._apply_agent_config_updates(agent_id, AgentConfigUpdate(description="Updated"))
        saved = await db.get_agent(agent_id)
        assert saved is not None
        assert response.description == saved.description == "Updated"

        with pytest.raises(PermissionError, match="Cannot change MainAgent parent assignments"):
            await SubAgentService.update_sub_agent(agent_id, {"parent_ids": [str(uuid4())]})
        assert await SubAgentService.list_parent_agent_ids(agent_id) == []
    finally:
        await _delete_agents(db, [agent_id])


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


async def test_evaluated_agent_clone_preserves_behavior_without_mutating_source_or_adding_unselected_tools(
    processing_tool_catalog,
) -> None:
    """Adoption keeps tested private prompt/policy/delegation settings and explicit selection."""
    from framework.database.migration_models import AgentSubagents, AgentTools, PromptBlock, PromptConfig
    from framework.guardrails.constants import PII_GUARDRAIL_ID

    db = await get_database()
    suffix = uuid4().hex
    parent_id, child_id = f"clone-source-{suffix}", f"clone-child-{suffix}"
    tool_id, excluded_tool_id = uuid4(), uuid4()
    created_id = None
    block_name = f"private_clone_{suffix}"
    body = "Keep the complete source evidence and confirm task scope."
    try:
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Agent(
                        id=parent_id,
                        name=f"CloneSource{suffix}",
                        is_system_agent=False,
                        voice="default",
                        style="default",
                        verbosity="low",
                        max_turns=17,
                        keep_messages=9,
                        additional_context={"policy": "source-policy"},
                        extra_metadata={"require_approval": True},
                    ),
                    Agent(id=child_id, name=f"CloneChild{suffix}", is_system_agent=False),
                    ToolModel(id=tool_id, name=f"clone_tool_{suffix}", source="custom"),
                    ToolModel(id=excluded_tool_id, name=f"excluded_clone_tool_{suffix}", source="custom"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    AgentTools(
                        agent_id=parent_id, tool_id=tool_id, config={"require_approval": False, "scope": "read-only"}
                    ),
                    AgentTools(agent_id=parent_id, tool_id=excluded_tool_id, config={"scope": "must-not-copy"}),
                    AgentSubagents(
                        parent_id=parent_id, child_id=child_id, config={"enabled": False, "require_approval": True}
                    ),
                ]
            )
            await session.commit()
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    PromptBlock(id=uuid4(), name=block_name, owner_agent_id=parent_id, body=body),
                    PromptConfig(agent_id=parent_id, block_ids=[block_name], configuration_source="tenant_custom"),
                ]
            )
            await session.commit()
        pii = await db.get_db_guardrail(slug=PII_GUARDRAIL_ID)
        async with db.async_session_factory() as session:
            from framework.guardrails.seeding import seed_default_guardrails_for_agent

            await seed_default_guardrails_for_agent(db, parent_id, session=session, guardrail_ids=[pii["id"]])
            await session.execute(
                text(
                    "UPDATE agent_guardrails SET config = jsonb_build_object('clone-policy', true) "
                    "WHERE agent_id=:id AND guardrail_slug=:slug"
                ),
                {"id": parent_id, "slug": PII_GUARDRAIL_ID},
            )
            await session.commit()
        source = await db.get_agent(parent_id)
        from framework.services.evaluation_config_integrity import configuration_fingerprint

        source_fingerprint = await configuration_fingerprint(parent_id, "clone-test")
        stale_name = f"StaleClone{suffix}"
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE agent_tools SET config = jsonb_build_object('scope', 'changed') "
                    "WHERE agent_id=:id AND tool_id=CAST(:tool AS uuid)"
                ),
                {"id": parent_id, "tool": str(tool_id)},
            )
            await session.commit()
        with pytest.raises(ValueError, match="assigned resources changed"):
            await SubAgentService.create_sub_agent(
                parent_agent_id=parent_id,
                parent_ids=[],
                user_id="clone-test",
                name=stale_name,
                description="Must not persist",
                tool_ids=[str(tool_id)],
                kb_ids=[],
                skill_ids=[],
                artifact_ids=[],
                guardrail_ids=[PII_GUARDRAIL_ID],
                block_ids=[block_name],
                clone_source_agent_id=parent_id,
                clone_source_config_fingerprint=source_fingerprint,
            )
        async with db.async_session_factory() as session:
            assert (
                await session.execute(text("SELECT count(*) FROM agents WHERE name=:name"), {"name": stale_name})
            ).scalar_one() == 0
            await session.execute(
                text(
                    "UPDATE agent_tools SET config = "
                    "jsonb_build_object('require_approval', false, 'scope', 'read-only') "
                    "WHERE agent_id=:id AND tool_id=CAST(:tool AS uuid)"
                ),
                {"id": parent_id, "tool": str(tool_id)},
            )
            await session.commit()
        created = await SubAgentService.create_sub_agent(
            parent_agent_id=parent_id,
            parent_ids=[],
            user_id="clone-test",
            name=f"CloneAdopted{suffix}",
            description="Tested candidate",
            max_turns=23,
            verbosity="medium",
            tool_ids=[str(tool_id)],
            tool_approval_overrides={str(tool_id): True},
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[PII_GUARDRAIL_ID],
            block_ids=[block_name],
            clone_source_agent_id=parent_id,
            clone_source_config_fingerprint=source_fingerprint,
        )
        created_id = created.id
        saved = await db.get_agent(created_id)
        assert (saved.max_turns, saved.keep_messages, saved.verbosity, saved.additional_context) == (
            23,
            9,
            "medium",
            {"policy": "source-policy"},
        )
        assert saved.metadata["require_approval"] is True
        async with db.async_session_factory() as session:
            tools = (
                await session.execute(
                    text(
                        "SELECT t.id::text,a.config,t.name FROM agent_tools a JOIN tools t ON t.id=a.tool_id "
                        "WHERE a.agent_id=:id AND a.is_active=true"
                    ),
                    {"id": created_id},
                )
            ).all()
            assert {row[0]: row[1] for row in tools if not row[1].get("_managed_by_tool_requirement")} == {
                str(tool_id): {"require_approval": True, "scope": "read-only"}
            }
            assert str(excluded_tool_id) not in {row[0] for row in tools}
            assert {row[2] for row in tools if row[1].get("_managed_by_tool_requirement")} == {
                "get_cached_result",
                "search_current_conversation",
                "search_past_conversations",
                "read_conversation",
                "search_attachments",
                "read_attachment",
                "get_mention_context",
            }
            relations = (
                await session.execute(
                    text(
                        "SELECT parent_id,child_id,config FROM agent_subagents "
                        "WHERE parent_id=ANY(:ids) AND is_active=true"
                    ),
                    {"ids": [parent_id, created_id]},
                )
            ).all()
            assert {(r.parent_id, r.child_id) for r in relations} == {(parent_id, child_id), (created_id, child_id)}
            assert all(r.config == {"enabled": False, "require_approval": True} for r in relations)
            blocks = (
                await session.execute(
                    text(
                        "SELECT owner_agent_id,body FROM prompt_blocks "
                        "WHERE owner_agent_id=ANY(:ids) AND name=:name AND is_active=true"
                    ),
                    {"ids": [parent_id, created_id], "name": block_name},
                )
            ).all()
            assert {(r.owner_agent_id, r.body) for r in blocks} == {(parent_id, body), (created_id, body)}
            policies = (
                await session.execute(
                    text(
                        "SELECT agent_id,instance_id,config FROM agent_guardrails "
                        "WHERE agent_id=ANY(:ids) AND guardrail_slug=:slug"
                    ),
                    {"ids": [parent_id, created_id], "slug": PII_GUARDRAIL_ID},
                )
            ).all()
            assert len(policies) == 2
            assert policies[0].instance_id != policies[1].instance_id
            assert all(row.config == {"clone-policy": True} for row in policies)
        assert await db.get_agent(parent_id) == source
    finally:
        await _delete_agents(db, [parent_id, child_id, *([created_id] if created_id else [])])
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM tools WHERE id=ANY(CAST(:ids AS uuid[]))"),
                {"ids": [str(tool_id), str(excluded_tool_id)]},
            )
            await session.commit()
