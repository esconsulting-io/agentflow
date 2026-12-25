"""Protect exact assignment/availability scope without reading tenant-wide payloads."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import delete, event

from agentflow_core.agent_lab.agent_lab_resource_reads import (
    get_agent_lab_available_resource_ids,
    get_agent_lab_resource_options,
)
from agentflow_core.agent_tool_requirements import sync_agent_tool_requirements
from agentflow_core.app import agent_lab_promotion, candidate_config
from agentflow_core.app.endpoints import agent_lab
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    Agent,
    AgentArtifacts,
    AgentSkills,
    AgentTools,
    ArtifactModel,
    SkillModel,
    ToolModel,
)
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("catalog_size", [1, 1201])
@pytest.mark.parametrize("include_body", [True, False])
async def test_lab_resources_preserve_hidden_assignments_and_only_offer_available_assigned_rows(
    processing_tenant,
    processing_tool_catalog,
    monkeypatch,
    catalog_size,
    include_body,
):
    db = await get_database()
    agent_id, other_agent = uuid4().hex, uuid4().hex
    skills, artifacts, tools = [[uuid4() for _ in range(catalog_size + 4)] for _ in range(3)]
    now = datetime(2026, 1, 1)
    archived = datetime(2026, 1, 1, tzinfo=UTC)
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(
                    id=agent_id,
                    name=agent_id,
                    is_system_agent=False,
                    llm_config={"model": "openai/gpt-5.4", "temperature": 1},
                ),
                Agent(id=other_agent, name=other_agent, is_system_agent=False),
            ]
        )
        session.add_all(
            [
                SkillModel(
                    id=ident,
                    name=str(ident),
                    description="Fixture",
                    body="body" * 2000,
                    available=index != 1,
                    archived_at=datetime.now(UTC) if index == 2 else None,
                    required_tools=[str(tools[0])],
                )
                for index, ident in enumerate(skills)
            ]
        )
        session.add_all(
            [
                ArtifactModel(
                    id=ident,
                    name=str(ident),
                    description="Fixture",
                    label="Fixture",
                    body="body" * 2000,
                    mdx_source="mdx" * 2000,
                    example_data={"data": "x" * 6000},
                    supports_streaming=False,
                    available=index != 1,
                    archived_at=None if index != 2 else datetime.now(UTC),
                )
                for index, ident in enumerate(artifacts)
            ]
        )
        session.add_all(
            [
                ToolModel(
                    is_public=True,
                    id=ident,
                    name=str(ident),
                    source="custom",
                    available=index != 1,
                    function_code="export function fixture_tool() {\n  return 'ok';\n}\n",
                    configuration={"parameters": {}, "sandbox_mode": "sugarbun", "export_name": "fixture_tool"},
                    created_at=now + timedelta(seconds=index),
                )
                for index, ident in enumerate(tools)
            ]
        )
        await session.flush()
        session.add_all(
            [
                *[
                    AgentSkills(agent_id=agent_id, skill_id=ident, archived_at=archived if index == 3 else None)
                    for index, ident in enumerate(skills[:4])
                ],
                *[
                    AgentArtifacts(agent_id=agent_id, artifact_id=ident, archived_at=archived if index == 3 else None)
                    for index, ident in enumerate(artifacts[:4])
                ],
                AgentSkills(agent_id=other_agent, skill_id=skills[4]),
                AgentArtifacts(agent_id=other_agent, artifact_id=artifacts[4]),
                AgentTools(agent_id=agent_id, tool_id=tools[0]),
                AgentTools(agent_id=agent_id, tool_id=tools[1]),
            ]
        )
        await session.commit()
    # Tenant convergence grants the loaders the agent's selected skills and artifacts require.
    await sync_agent_tool_requirements(db, agent_ids=[agent_id])
    loaders = await ToolService.list_tools_by_names(["load_artifact_spec", "load_skill"])
    engine = db.engine.sync_engine
    try:
        counts = {"sql": 0, "checkouts": 0}

        def query(*args):
            counts["sql"] += 1

        def checkout(*args):
            counts["checkouts"] += 1

        event.listen(engine, "after_cursor_execute", query)
        event.listen(engine, "checkout", checkout)
        try:
            catalog = await get_agent_lab_resource_options(db, agent_id, include_body=include_body)
        finally:
            event.remove(engine, "after_cursor_execute", query)
            event.remove(engine, "checkout", checkout)
        assert counts == {"sql": 2, "checkouts": 1}
        assert catalog.skill_ids == set(map(str, skills[:3]))
        assert catalog.artifact_ids == set(map(str, artifacts[:3]))
        assert [row["id"] for row in catalog.skills] == [str(skills[0])]
        assert catalog.skills[0]["body"] == ("body" * 2000 if include_body else "")
        assert catalog.skills[0]["required_tools"] == [str(tools[0])]
        assert [row["id"] for row in catalog.artifacts] == [str(artifacts[0])]
        assert set(catalog.artifacts[0]) == {"id", "name", "description", "body", "label"}
        assert catalog.artifacts[0]["body"] == ("body" * 2000 if include_body else "")
        assert await get_agent_lab_available_resource_ids(db, agent_id) == ({str(skills[0])}, {str(artifacts[0])})
        selected_tools = await ToolService.list_tools_by_ids([str(tools[0]), str(tools[1])])
        assert [tool.id for tool in selected_tools] == [str(tools[0])]
        if catalog_size > 1000:
            assert str(tools[0]) not in {tool.id for tool in await ToolService.list_tools()}
        monkeypatch.setattr(candidate_config, "resolve_tenant_model", _resolve_model)
        monkeypatch.setattr(candidate_config, "build_llm_config", lambda config, **_kwargs: config)
        # A run's tool scope must carry every tool its selected skills and artifacts depend on.
        complete_tools = [str(tools[0]), *(tool.id for tool in loaders)]
        accepted = await agent_lab.resolve_candidate_overrides(
            agent_lab.CandidateConfigOverrides(
                selected_tools=complete_tools, skills=[str(skills[0])], artifacts=[str(artifacts[0])]
            ),
            db=db,
            agent_id=agent_id,
            tenant_id=processing_tenant,
            principal=authenticated_principal_fixture(user_id="agent-lab-resource-user", tenant_name=processing_tenant),
        )
        assert accepted.selected_tools == complete_tools
        with pytest.raises(HTTPException) as incomplete:
            await agent_lab.resolve_candidate_overrides(
                agent_lab.CandidateConfigOverrides(
                    selected_tools=[str(tools[0])], skills=[str(skills[0])], artifacts=[str(artifacts[0])]
                ),
                db=db,
                agent_id=agent_id,
                tenant_id=processing_tenant,
                principal=authenticated_principal_fixture(
                    user_id="agent-lab-resource-user", tenant_name=processing_tenant
                ),
            )
        assert incomplete.value.status_code == 422
        assert incomplete.value.detail == "Run tool scope excludes required tool dependencies: load_artifact_spec"
        assert accepted.skills == [str(skills[0])]
        assert accepted.artifacts == [str(artifacts[0])]
        for field, label, invalid_values in [
            ("selected_tools", "tools", [str(tools[1]), str(tools[4])]),
            ("skills", "skills", [str(value) for value in skills[1:5]] + ["skill-name"]),
            ("artifacts", "artifacts", [str(value) for value in artifacts[1:5]] + ["artifact-name"]),
        ]:
            for value in invalid_values:
                with pytest.raises(HTTPException) as rejected:
                    await agent_lab.resolve_candidate_overrides(
                        agent_lab.CandidateConfigOverrides(**{field: [value]}),
                        db=db,
                        agent_id=agent_id,
                        tenant_id=processing_tenant,
                        principal=authenticated_principal_fixture(
                            user_id="agent-lab-resource-user", tenant_name=processing_tenant
                        ),
                    )
                assert rejected.value.status_code == 422
                assert rejected.value.detail == f"Configuration references unknown {label}: {[value]}"
        with pytest.raises(HTTPException) as duplicate:
            await agent_lab.resolve_candidate_overrides(
                agent_lab.CandidateConfigOverrides(skills=[str(skills[0])] * 2),
                db=db,
                agent_id=agent_id,
                tenant_id=processing_tenant,
                principal=authenticated_principal_fixture(
                    user_id="agent-lab-resource-user", tenant_name=processing_tenant
                ),
            )
        assert duplicate.value.status_code == 422
        assert duplicate.value.detail == "Configuration contains duplicate skills assignments"
        assert engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(delete(Agent).where(Agent.id.in_([agent_id, other_agent])))
            for model, ids in [(SkillModel, skills), (ArtifactModel, artifacts), (ToolModel, tools)]:
                await session.execute(delete(model).where(model.id.in_(ids)))
            await session.commit()


async def _resolve_model(*args, **kwargs):
    return SimpleNamespace(model="openai/gpt-5.4", policy=SimpleNamespace(mode="platform"))


@pytest.mark.parametrize("evaluated", [False, True])
@pytest.mark.parametrize("hidden", [False, True])
async def test_lab_promotion_preserves_source_owned_prompts_and_runtime_resources(
    processing_tool_catalog,
    processing_tenant,
    monkeypatch,
    evaluated,
    hidden,
):
    """Manual and evaluated promotion retain private prompts and active hidden assignments without reviving others."""
    from sqlalchemy import select, update

    from agentflow_core.catalog.evaluation_config_integrity import configuration_fingerprint
    from agentflow_core.database.migration_models import PromptBlock, PromptConfig, TenantConfigModel
    from agentflow_core.extensions import register_catalog_exposure_policy
    from agentflow_core.extensions.contributions import extension_contribution_registry
    from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
    from tests.fixtures.tenant_model_policy import use_platform_provider_keys

    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "XAI_API_KEY")
    db = await get_database()
    source_id = str(uuid4())
    suffix = uuid4().hex
    skill_ids, artifact_ids = [uuid4() for _ in range(3)], [uuid4() for _ in range(3)]
    hidden_tool = uuid4()
    policy_snapshot = extension_contribution_registry.snapshot()
    created_id = None
    principal = authenticated_principal_fixture(user_id=f"lab-clone-{suffix}", tenant_name=processing_tenant)
    source_llm_config = {
        "model": "xai/grok-4.7",
        "temperature": 0.6,
        "top_p": 0.8,
        "frequency_penalty": 0.2,
        "presence_penalty": 0.3,
    }
    tested_runtime = {"model": "openai/gpt-6.1-sol", "reasoning": {"mode": "effort", "effort": "medium"}}
    try:
        async with db.async_session_factory() as session:
            await get_tenant_llm_service()._lock_model_policy_state_in_session(session)
            await session.execute(
                update(TenantConfigModel).values(
                    llm_enabled_models=[source_llm_config["model"], tested_runtime["model"]]
                )
            )
            session.add(
                Agent(id=source_id, name=f"LabCloneSource{suffix}", is_system_agent=False, llm_config=source_llm_config)
            )
            session.add(ToolModel(is_public=True, id=hidden_tool, name=f"hidden_clone_{suffix}", source="custom"))
            for index, ident in enumerate(skill_ids):
                session.add(
                    SkillModel(
                        id=ident,
                        name=f"clone_skill_{index}_{suffix}",
                        description="Clone skill",
                        available=index != 1,
                        archived_at=datetime.now(UTC) if index == 2 else None,
                    )
                )
            for index, ident in enumerate(artifact_ids):
                session.add(
                    ArtifactModel(
                        id=ident,
                        name=f"clone_artifact_{index}_{suffix}",
                        label="Clone artifact",
                        description="Clone artifact",
                        available=index != 1,
                        archived_at=None if index != 2 else datetime.now(UTC),
                    )
                )
            await session.flush()
            session.add_all(
                [
                    AgentTools(agent_id=source_id, tool_id=hidden_tool, config={"scope": "source-only"}),
                    PromptBlock(id=uuid4(), name="instructions", owner_agent_id=source_id, body=f"Source {suffix}"),
                    PromptConfig(agent_id=source_id, block_ids=["instructions"], configuration_source="tenant_custom"),
                    *[AgentSkills(agent_id=source_id, skill_id=ident) for ident in skill_ids],
                    *[AgentArtifacts(agent_id=source_id, artifact_id=ident) for ident in artifact_ids],
                ]
            )
            await session.commit()
        if hidden:
            register_catalog_exposure_policy(
                "test.lab-runtime-clone",
                hidden_tools={f"hidden_clone_{suffix}"},
                hidden_artifacts={f"clone_artifact_0_{suffix}"},
            )
        fingerprint = await configuration_fingerprint(source_id, principal.user_id)
        created = await agent_lab_promotion.create_improved_agent(
            source_agent_id=source_id,
            name=f"LabCloneWinner{suffix}",
            description="Validated clone",
            current_user=principal,
            tested_user_id=principal.user_id,
            effective_config=None,
            runtime_overrides={} if evaluated else tested_runtime,
            tested_runtime=tested_runtime if evaluated else None,
            source_config_fingerprint=fingerprint,
            runtime_defaults=None,
            creation_metadata={},
        )
        created_id = created.agent_id
        assert (await AgentDefinitionStore(db).get_agent(created_id)).llm_config == tested_runtime
        assert (await AgentDefinitionStore(db).get_agent(source_id)).llm_config == source_llm_config
        assert await configuration_fingerprint(source_id, principal.user_id) == fingerprint
        assert await AgentAssignmentStore(db).get_skills(created_id) == [str(skill_ids[0])]
        assert await AgentAssignmentStore(db).get_artifacts(created_id) == [str(artifact_ids[0])]
        assert set(await AgentAssignmentStore(db).get_skills(source_id)) == set(map(str, skill_ids))
        assert set(await AgentAssignmentStore(db).get_artifacts(source_id)) == set(map(str, artifact_ids))
        async with db.async_session_factory() as session:
            selected_tools = await session.scalars(
                select(AgentTools.tool_id).where(AgentTools.agent_id == created_id, AgentTools.live())
            )
            assert hidden_tool in set(selected_tools)
            assert await session.scalar(
                select(AgentTools.config).where(AgentTools.agent_id == created_id, AgentTools.tool_id == hidden_tool)
            ) == {"scope": "source-only"}
            for owner_id in (source_id, created_id):
                assert (
                    await session.scalar(
                        select(PromptBlock.body).where(
                            PromptBlock.owner_agent_id == owner_id, PromptBlock.name == "instructions"
                        )
                    )
                    == f"Source {suffix}"
                )
                assert await session.scalar(
                    select(PromptConfig.block_ids).where(
                        PromptConfig.agent_id == owner_id, PromptConfig.user_id.is_(None)
                    )
                ) == ["instructions"]
    finally:
        extension_contribution_registry.restore(policy_snapshot)
        async with db.async_session_factory() as session:
            await session.execute(delete(Agent).where(Agent.id.in_([source_id, *([created_id] if created_id else [])])))
            await session.execute(delete(SkillModel).where(SkillModel.id.in_(skill_ids)))
            await session.execute(delete(ArtifactModel).where(ArtifactModel.id.in_(artifact_ids)))
            await session.execute(delete(ToolModel).where(ToolModel.id == hidden_tool))
            await session.commit()
