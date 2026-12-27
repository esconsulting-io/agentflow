"""Database-backed regression tests for the sub-agent handoff review fixes.

These exercise real save round-trips through the sub-agents service and the
management config route:

* Unavailable-but-assigned artifacts and disabled-but-assigned skills must survive a hydrate -> save round
  trip (catalog availability is runtime visibility, not referential
  integrity), while genuinely missing/inactive ids still fail loudly.
* Evaluated clones retain exactly the selected active hidden tools/artifacts from their source,
  reject hidden resources without an active available assignment, and leave the source unchanged.
* MainAgent cannot be reparented through the ``parent_ids``-only path, but a
  non-MainAgent system sub-agent still can.
* System sub-agents can persist memory preferences across catalog convergence
  while code-managed configuration stays protected.
* The management config route rejects edits to system sub-agents while leaving
  MainAgent and regular user agents editable.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import text

from agentflow_core.agents.configuration_service import (
    AgentConfigurationService,
    InvalidToolAssignmentsError,
    validate_artifact_ids,
    validate_skill_ids,
    validate_tool_ids,
)
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.guardrail_assignments import GuardrailAssignmentStore
from agentflow_core.config import agent_identity
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, ArtifactModel, SkillModel, ToolModel
from agentflow_core.extensions import register_catalog_exposure_policy
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.guardrails.catalog_store import GuardrailCatalogStore
from agentflow_core.knowledge.kb_retrieval_options import KBRetrievalOptions
from agentflow_core.memory_policy import MemoryPolicy
from tests.fixtures.agent_assignments import update_agent_configuration

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tool_catalog"),
]


async def test_bundled_agent_admin_edits_survive_catalog_convergence(monkeypatch) -> None:
    from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService

    validate_model = AsyncMock()
    monkeypatch.setattr(TenantLLMService, "validate_agent_model_selection_in_session", validate_model)
    db = await get_database()
    agent_id = str(uuid4())
    shipped = {
        "agent_id": agent_id,
        "name": f"BundledAgent{uuid4().hex}",
        "is_system_agent": True,
        "description": "Shipped description",
        "icon": "star",
        "metadata": {"label": "Shipped label", "icon_color": "blue"},
        "llm_config": {"model": "openai/gpt-5.4"},
    }
    try:
        await AgentDefinitionStore(db).upsert_agent(shipped, preserve_system_overrides=True)
        await AgentConfigurationService.update_agent(
            agent_id,
            {
                "description": "Tenant description",
                "label": "Tenant label",
                "llm_config": {"model": "openai/gpt-5.4-mini"},
                "voice": "default",
                "max_turns": 5,
            },
        )
        assert validate_model.await_args.args[-1] == "openai/gpt-5.4-mini"
        converged = await AgentDefinitionStore(db).upsert_agent(
            {**shipped, "icon": "circle", "max_turns": 10},
            preserve_system_overrides=True,
        )

        assert converged.name == shipped["name"]
        assert converged.description == "Tenant description"
        assert converged.metadata["label"] == "Tenant label"
        assert converged.metadata["icon_color"] == "blue"
        assert converged.icon == "circle"
        assert converged.llm_config["model"] == "openai/gpt-5.4-mini"
        assert converged.max_turns == 5

        await AgentConfigurationService.update_agent(agent_id, {"label": ""})
        restored = await AgentDefinitionStore(db).upsert_agent(shipped, preserve_system_overrides=True)
        assert restored.metadata["label"] == "Shipped label"
    finally:
        await _delete_agents(db, [agent_id])


async def test_system_subagent_memory_policy_round_trip_preserves_code_managed_configuration() -> None:
    """Bundled agents can save recall preferences independently of the shipped description."""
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
            await AgentConfigurationService.update_agent(
                agent_id,
                {
                    "memory_policy": policy.model_dump(),
                    "kb_retrieval_options": kb_options.model_dump(),
                },
            )
            await AgentDefinitionStore(db).upsert_agent(
                {"name": agent_name, "description": description, "is_system_agent": True}
            )

            saved = await AgentDefinitionStore(db).get_agent(agent_id)
            assert saved is not None
            assert saved.memory_policy == policy
            assert saved.kb_retrieval_options == kb_options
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
                archived_at=None,
            )
        )
        session.add(
            ArtifactModel(
                id=artifact_id,
                name=f"handoff_artifact_{suffix}",
                description="Handoff round-trip artifact probe",
                label="Handoff Probe",
                available=True,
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
                WHERE agent_id = :agent_id AND archived_at IS NULL
                ORDER BY tool_id
                """
            ),
            {"agent_id": agent_id},
        )
    return list(rows.scalars())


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
                    Agent(id=agent_id, name=f"InactiveHiddenAgent{suffix}", is_system_agent=False),
                    ToolModel(
                        is_public=True,
                        id=hidden_tool_id,
                        name=hidden_tool_name,
                        description="Historically assigned hidden tool",
                        source="custom",
                    ),
                ]
            )
            await session.commit()

        await update_agent_configuration(db, agent_id, {}, tool_ids=[str(hidden_tool_id)])
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agent_tools SET archived_at = now() WHERE agent_id = :agent_id AND tool_id = :tool_id"),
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


async def test_disabled_catalog_ids_validate_as_assignments() -> None:
    """An unavailable but active skill still validates, an unavailable artifact does not, a missing id fails loudly."""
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


async def test_agent_update_preserves_bundled_registration_name() -> None:
    db = await get_database()
    suffix = uuid4().hex[:12]
    system_agent_id = f"handoff-system-{suffix}"

    try:
        async with db.async_session_factory() as session:
            session.add(
                Agent(
                    id=system_agent_id,
                    name=f"HandoffSystem{suffix}",
                    description="Bundled sub-agent",
                    is_system_agent=True,
                )
            )
            await session.commit()

        with pytest.raises(PermissionError, match="Use the display name to rename a bundled agent"):
            await AgentConfigurationService.update_agent(system_agent_id, {"name": "DifferentRegistration"})

        with pytest.raises(PermissionError, match="Cannot edit bundled agent internal fields: is_system_agent"):
            await AgentConfigurationService.update_agent(system_agent_id, {"is_system_agent": False})
    finally:
        await _delete_agents(db, [system_agent_id])


async def test_main_agent_configuration_is_editable_but_always_available(monkeypatch) -> None:
    """Own the root-agent identity and prove persisted edits and the always-available rule."""
    db = await get_database()
    agent_id = str(uuid4())
    agent_name = f"HandoffMain{uuid4().hex}"
    monkeypatch.setattr(agent_identity, "MAIN_AGENT_NAME", agent_name)

    try:
        async with db.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=agent_name, description="Original", is_system_agent=True))
            await session.commit()

        response = await AgentConfigurationService.update_agent(agent_id, {"description": "Updated"})
        saved = await AgentDefinitionStore(db).get_agent(agent_id)
        assert saved is not None and response is not None
        assert response.description == saved.description == "Updated"

        with pytest.raises(ValueError, match="always available"):
            await AgentConfigurationService.update_agent(agent_id, {"available": False})
        saved = await AgentDefinitionStore(db).get_agent(agent_id)
        assert saved is not None and saved.available is True
    finally:
        await _delete_agents(db, [agent_id])


async def test_non_main_system_subagent_can_change_parents() -> None:
    from agentflow_core.agents.agent_factory import AgentFactory
    from agentflow_core.agents.sub_agent import SubAgent

    class HandoffSystemSubAgent(SubAgent):
        pass

    registered = AgentFactory.list_implementations()
    db = await get_database()
    suffix = uuid4().hex[:12]
    AgentFactory.register_implementation(f"HandoffSysChild{suffix}", HandoffSystemSubAgent)
    child_id = f"handoff-sysreparent-child-{suffix}"
    parent_a_id = f"handoff-sysreparent-a-{suffix}"
    parent_b_id = f"handoff-sysreparent-b-{suffix}"

    try:
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Agent(id=child_id, name=f"HandoffSysChild{suffix}", is_system_agent=True),
                    Agent(id=parent_a_id, name=f"HandoffSysParentA{suffix}", is_system_agent=True),
                    Agent(id=parent_b_id, name=f"HandoffSysParentB{suffix}", is_system_agent=True),
                ]
            )
            await session.flush()
            await session.execute(
                text("INSERT INTO agent_subagents (parent_id, child_id, archived_at) VALUES (:p, :c, NULL)"),
                {"p": parent_a_id, "c": child_id},
            )
            await session.commit()

        await AgentConfigurationService.assign_sub_agent(parent_b_id, child_id)
        await AgentConfigurationService.unassign_sub_agent(parent_a_id, child_id)

        assert await AgentConfigurationService.list_active_parent_ids_by_child([child_id]) == {child_id: [parent_b_id]}
    finally:
        await _delete_agents(db, [child_id, parent_a_id, parent_b_id])
        AgentFactory.clear_registrations_for_testing()
        for name, implementation in registered.items():
            AgentFactory.register_implementation(name, implementation)


async def test_evaluated_agent_clone_preserves_behavior_without_mutating_source_or_adding_unselected_tools(
    processing_tool_catalog,
) -> None:
    """Adoption keeps tested private prompt/policy/delegation settings and explicit selection."""
    from agentflow_core.database.migration_models import (
        AgentArtifacts,
        AgentSubagents,
        AgentTools,
        PromptBlock,
        PromptConfig,
    )
    from agentflow_core.guardrails.constants import PII_GUARDRAIL_ID

    db = await get_database()
    suffix = uuid4().hex
    parent_id, child_id = f"clone-source-{suffix}", f"clone-child-{suffix}"
    tool_id, excluded_tool_id = uuid4(), uuid4()
    artifact_id, excluded_artifact_id = uuid4(), uuid4()
    policy_snapshot = extension_contribution_registry.snapshot()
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
                    ),
                    Agent(id=child_id, name=f"CloneChild{suffix}", is_system_agent=False),
                    ToolModel(is_public=True, id=tool_id, name=f"clone_tool_{suffix}", source="custom"),
                    ToolModel(
                        is_public=True, id=excluded_tool_id, name=f"excluded_clone_tool_{suffix}", source="custom"
                    ),
                    ArtifactModel(
                        id=artifact_id,
                        name=f"clone_artifact_{suffix}",
                        label="Selected",
                        description="Selected clone artifact",
                        available=True,
                    ),
                    ArtifactModel(
                        id=excluded_artifact_id,
                        name=f"excluded_clone_artifact_{suffix}",
                        label="Excluded",
                        description="Excluded clone artifact",
                        available=True,
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    AgentTools(
                        agent_id=parent_id, tool_id=tool_id, config={"require_approval": False, "scope": "read-only"}
                    ),
                    AgentTools(agent_id=parent_id, tool_id=excluded_tool_id, config={"scope": "must-not-copy"}),
                    AgentSubagents(parent_id=parent_id, child_id=child_id, config={"require_approval": True}),
                    AgentArtifacts(agent_id=parent_id, artifact_id=artifact_id),
                    AgentArtifacts(agent_id=parent_id, artifact_id=excluded_artifact_id),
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
        register_catalog_exposure_policy(
            "test.clone",
            hidden_tools={f"clone_tool_{suffix}", f"excluded_clone_tool_{suffix}"},
            hidden_artifacts={f"clone_artifact_{suffix}", f"excluded_clone_artifact_{suffix}"},
        )
        with pytest.raises(InvalidToolAssignmentsError, match="not found or inactive"):
            await validate_tool_ids(db, [str(tool_id)])
        with pytest.raises(ValueError, match="not found, inactive, or unavailable"):
            await validate_artifact_ids(db, [str(artifact_id)])
        pii = await GuardrailCatalogStore(db).get_db_guardrail(PII_GUARDRAIL_ID)
        async with db.async_session_factory() as session:
            await GuardrailAssignmentStore(db).assign_guardrails_in_session(
                session, parent_id, [pii["id"]], assigned_by="clone-test"
            )
            await session.execute(
                text(
                    "UPDATE agent_guardrails a SET config = jsonb_build_object('clone-policy', true) "
                    "FROM guardrails g WHERE g.id = a.guardrail_id AND a.agent_id=:id AND g.slug=:slug"
                ),
                {"id": parent_id, "slug": PII_GUARDRAIL_ID},
            )
            await session.commit()
        source = await AgentDefinitionStore(db).get_agent(parent_id)
        from agentflow_core.catalog.evaluation_config_integrity import configuration_fingerprint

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
            await AgentConfigurationService.create_agent(
                parent_ids=[],
                user_id="clone-test",
                name=stale_name,
                description="Must not persist",
                tool_ids=[str(tool_id)],
                kb_ids=[],
                skill_ids=[],
                artifact_ids=[str(artifact_id)],
                guardrail_ids=[PII_GUARDRAIL_ID],
                block_ids=[block_name],
                clone_source_agent_id=parent_id,
                clone_source_config_fingerprint=source_fingerprint,
                clone_source_user_id="clone-test",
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
        created = await AgentConfigurationService.create_agent(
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
            artifact_ids=[str(artifact_id)],
            guardrail_ids=[PII_GUARDRAIL_ID],
            block_ids=[block_name],
            clone_source_agent_id=parent_id,
            clone_source_config_fingerprint=source_fingerprint,
            clone_source_user_id="clone-test",
        )
        created_id = created.id
        saved = await AgentDefinitionStore(db).get_agent(created_id)
        assert (saved.max_turns, saved.keep_messages, saved.verbosity, saved.additional_context) == (
            23,
            9,
            "medium",
            {"policy": "source-policy"},
        )
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT config FROM agent_subagents WHERE parent_id=:id AND child_id=:child"),
                    {"id": created_id, "child": child_id},
                )
            ) == {"require_approval": True}
            tools = (
                await session.execute(
                    text(
                        "SELECT t.id::text,a.config,t.name FROM agent_tools a JOIN tools t ON t.id=a.tool_id "
                        "WHERE a.agent_id=:id AND a.archived_at IS NULL"
                    ),
                    {"id": created_id},
                )
            ).all()
            assert {row[0]: row[1] for row in tools if not row[1].get("_managed_by_tool_requirement")} == {
                str(tool_id): {"require_approval": True, "scope": "read-only"}
            }
            assert str(excluded_tool_id) not in {row[0] for row in tools}
            artifacts = await session.execute(
                text("SELECT artifact_id::text FROM agent_artifacts WHERE agent_id=:id AND archived_at IS NULL"),
                {"id": created_id},
            )
            assert set(artifacts.scalars()) == {str(artifact_id)}
            assert {row[2] for row in tools if row[1].get("_managed_by_tool_requirement")} == {
                "get_cached_result",
                "load_artifact_spec",
                "read_artifact",
                "update_artifact",
                "search_current_conversation",
                "search_past_conversations",
                "read_conversation",
                "search_attachments",
                "search_attachment_text",
                "read_attachment",
                "get_mention_context",
            }
            relations = (
                await session.execute(
                    text(
                        "SELECT parent_id,child_id FROM agent_subagents WHERE parent_id=ANY(:ids) "
                        "AND archived_at IS NULL"
                    ),
                    {"ids": [parent_id, created_id]},
                )
            ).all()
            assert {(r.parent_id, r.child_id) for r in relations} == {(parent_id, child_id), (created_id, child_id)}
            blocks = (
                await session.execute(
                    text(
                        "SELECT owner_agent_id,body FROM prompt_blocks WHERE owner_agent_id=ANY(:ids) AND "
                        "name=:name AND archived_at IS NULL"
                    ),
                    {"ids": [parent_id, created_id], "name": block_name},
                )
            ).all()
            assert {(r.owner_agent_id, r.body) for r in blocks} == {(parent_id, body), (created_id, body)}
            policies = (
                await session.execute(
                    text(
                        "SELECT a.agent_id,a.instance_id,a.config FROM agent_guardrails a "
                        "JOIN guardrails g ON g.id = a.guardrail_id WHERE a.agent_id=ANY(:ids) AND g.slug=:slug"
                    ),
                    {"ids": [parent_id, created_id], "slug": PII_GUARDRAIL_ID},
                )
            ).all()
            assert len(policies) == 2
            assert policies[0].instance_id != policies[1].instance_id
            assert all(row.config == {"clone-policy": True} for row in policies)
        assert await AgentDefinitionStore(db).get_agent(parent_id) == source
    finally:
        extension_contribution_registry.restore(policy_snapshot)
        await _delete_agents(db, [parent_id, child_id, *([created_id] if created_id else [])])
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM tools WHERE id=ANY(CAST(:ids AS uuid[]))"),
                {"ids": [str(tool_id), str(excluded_tool_id)]},
            )
            await session.execute(
                text("DELETE FROM artifacts WHERE id=ANY(CAST(:ids AS uuid[]))"),
                {"ids": [str(artifact_id), str(excluded_artifact_id)]},
            )
            await session.commit()


@pytest.mark.parametrize("resource_kind", ["tool", "artifact"])
@pytest.mark.parametrize("invalid_state", ["unassigned", "inactive_assignment", "unavailable"])
async def test_clone_rejects_hidden_resources_without_an_active_available_source_assignment(
    resource_kind: str, invalid_state: str
) -> None:
    """Cloning cannot grant hidden resources absent from its source's active runtime selection."""
    from agentflow_core.database.migration_models import AgentArtifacts, AgentTools

    db = await get_database()
    suffix = uuid4().hex
    agent_id, resource_id = f"clone-guard-{suffix}", uuid4()
    name = f"hidden_clone_{suffix}"
    policy_snapshot = extension_contribution_registry.snapshot()
    try:
        async with db.async_session_factory() as session:
            resource = (
                ToolModel(
                    is_public=True, id=resource_id, name=name, source="custom", available=invalid_state != "unavailable"
                )
                if resource_kind == "tool"
                else ArtifactModel(
                    id=resource_id,
                    name=name,
                    label="Hidden",
                    description="Hidden clone artifact",
                    available=invalid_state != "unavailable",
                )
            )
            session.add_all([Agent(id=agent_id, name=agent_id, is_system_agent=False), resource])
            await session.flush()
            if invalid_state != "unassigned":
                assignment = (
                    AgentTools(
                        agent_id=agent_id,
                        tool_id=resource_id,
                        archived_at=datetime.now(UTC) if invalid_state == "inactive_assignment" else None,
                    )
                    if resource_kind == "tool"
                    else AgentArtifacts(
                        agent_id=agent_id,
                        artifact_id=resource_id,
                        archived_at=datetime.now(UTC) if invalid_state == "inactive_assignment" else None,
                    )
                )
                session.add(assignment)
            await session.commit()
        register_catalog_exposure_policy(
            "test.clone-guard",
            hidden_tools={name} if resource_kind == "tool" else set(),
            hidden_artifacts={name} if resource_kind == "artifact" else set(),
        )
        validator = validate_tool_ids if resource_kind == "tool" else validate_artifact_ids
        with pytest.raises(ValueError, match="not found.*inactive"):
            await validator(db, [str(resource_id)], clone_source_agent_id=agent_id)
    finally:
        extension_contribution_registry.restore(policy_snapshot)
        await _delete_agents(db, [agent_id])
        async with db.async_session_factory() as session:
            model = ToolModel if resource_kind == "tool" else ArtifactModel
            await session.execute(sa.delete(model).where(model.id == resource_id))
            await session.commit()
