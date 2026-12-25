"""Draft skill activation uses production catalogs and loading without granting or saving it."""

from contextlib import ExitStack
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import select

from agentflow_core.app import agent_chat_execution
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.endpoints import chat_replay, shared
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bundled.tools.internal.load_skill import load_skill
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import clear_context, set_runtime_resources, set_tools
from agentflow_core.database.connection import get_current_tenant, get_database, set_current_tenant
from agentflow_core.database.migration_models import (
    Agent,
    AgentSkills,
    AgentTools,
    ConversationGrant,
    SkillModel,
    ToolModel,
)
from agentflow_core.database.proposed_assignments import proposed_setup_scope
from agentflow_core.evals.context import EvalChatContext
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.models.executable import EventType
from agentflow_core.models.proposed_setup import unsaved_skill_id
from agentflow_core.models.skill_preview import SkillPreviewDefinition, skill_definition_sha256
from agentflow_core.observability.usage_context import set_agent_id
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.prompts.builtins.dynamic.available_skills import PROMPT  # noqa: F401 - production registration
from agentflow_core.runtime_resources.composition import ResourceCompositionError, runtime_resource_catalog
from agentflow_core.skills.draft import SkillDraftContent
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.integration.test_manager_wait_runtime import _function_call

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


async def test_ephemeral_skill_uses_bound_loader_without_granting_or_persisting_catalog_state(
    processing_tenant, processing_tool_catalog
):
    db = await get_database()
    agent_id, skill_id, suffix = uuid4().hex, uuid4(), uuid4().hex[:12]
    name = "preview-" + suffix
    async with db.async_session_factory() as session, session.begin():
        loader_id = await session.scalar(select(ToolModel.id).where(ToolModel.name == "load_skill"))
        session.add_all(
            [
                Agent(id=agent_id, name="PreviewAgent" + suffix, is_system_agent=False),
                SkillModel(
                    id=skill_id,
                    name=name,
                    description="Original descriptor",
                    body="Original instructions.",
                    frontmatter={},
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [AgentSkills(agent_id=agent_id, skill_id=skill_id), AgentTools(agent_id=agent_id, tool_id=loader_id)]
        )
    source = SkillDraftContent(
        name=name,
        description="Draft alpha descriptor",
        body="Draft instructions.",
        files={"references/check.md": "Accepted reference content"},
    )

    def preview(definition):
        return SkillPreviewDefinition(
            draft_id="draft_" + suffix,
            agent_id=agent_id,
            content_sha256=skill_definition_sha256(definition),
            definition=definition,
        )

    accepted, unsaved_id = preview(source), unsaved_skill_id(agent_id, source)
    tools = frozenset({"load_skill"})
    bound = ExitStack()
    clear_context()
    try:
        set_full_context_fixture(
            bearer_token=None,
            tenant_id=processing_tenant,
            user_id=canonical_test_user_id("skill-preview"),
            agent_id=agent_id,
        )
        # The auth dependency binds the DB-routing tenant alongside the tool context.
        set_current_tenant(processing_tenant)
        set_tools(tools)
        baseline = await runtime_resource_catalog(db=db, agent_id=agent_id, tool_names=tools)
        set_runtime_resources(baseline)
        assert await load_skill(skill_name=name) == "Original instructions."
        original = await prompt_block_registry.build_blocks(
            "PreviewAgent" + suffix, names=["available_skills"], raise_on_error=True
        )
        assert "Original descriptor" in original["available_skills"]
        bound.enter_context(proposed_setup_scope(accepted.proposed_setup()))
        set_runtime_resources(await runtime_resource_catalog(db=db, agent_id=agent_id, tool_names=tools))
        isolated = RuntimeContext(memory_enabled=False, automated=True, tool_effects_mode="isolated")
        runtime = build_tool_runtime_context(
            call_id="skill_preview_" + suffix,
            agent_id=agent_id,
            tenant_id=processing_tenant,
            user_id=canonical_test_user_id("skill-preview"),
            request_context=isolated,
        )
        events = [
            event async for event in load_skill.get().run(input={"skill_name": name}, runtime=runtime, stream=False)
        ]
        loaded = await load_skill(skill_name=name)
        assert "Draft instructions." in loaded
        assert [event.content["result"] for event in events if event.type == EventType.END] == [loaded]
        assert "Draft instructions." in await load_skill(skill_name=name)
        assert await load_skill(skill_name=name, file_path="references/check.md") == "Accepted reference content"
        assert "references/check.md:1: Accepted reference content" in await load_skill(
            skill_name=name, action="search", query="Accepted"
        )
        alpha = await prompt_block_registry.build_blocks(
            "PreviewAgent" + suffix, names=["available_skills"], raise_on_error=True
        )
        assert (
            "Draft alpha descriptor" in alpha["available_skills"]
            and "Original descriptor" not in alpha["available_skills"]
        )
        beta = preview(source.model_copy(update={"description": "Draft beta descriptor"}))
        with proposed_setup_scope(beta.proposed_setup()):
            set_runtime_resources(await runtime_resource_catalog(db=db, agent_id=agent_id, tool_names=tools))
            changed = await prompt_block_registry.build_blocks(
                "PreviewAgent" + suffix, names=["available_skills"], raise_on_error=True
            )
        assert (
            "Draft beta descriptor" in changed["available_skills"]
            and "Draft alpha descriptor" not in changed["available_skills"]
        )
        set_agent_id("another-agent")
        with pytest.raises(ToolError) as foreign:
            await load_skill(skill_name=name)
        assert foreign.value.error_type == "SKILL_NOT_FOUND"
        set_agent_id(agent_id)
        for kwargs in (
            {"tool_names": frozenset()},
            {"tool_names": tools, "skill_scope": []},
        ):
            with pytest.raises(ResourceCompositionError):
                await runtime_resource_catalog(db=db, agent_id=agent_id, **kwargs)
        bound.close()
        set_runtime_resources(baseline)
        assert await load_skill(skill_name=name) == "Original instructions."
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(select(SkillModel.body).where(SkillModel.id == skill_id))
                == "Original instructions."
            )
            assert await session.scalar(select(SkillModel.id).where(SkillModel.id == unsaved_id)) is None
            assert (
                await session.scalars(select(AgentSkills.skill_id).where(AgentSkills.agent_id == agent_id))
            ).all() == [skill_id]
            assert (await session.scalars(select(AgentTools.tool_id).where(AgentTools.agent_id == agent_id))).all() == [
                loader_id
            ]
    finally:
        bound.close()
        clear_context()


async def test_trusted_preview_chat_loads_changed_draft_in_private_isolated_conversation(
    funded_agent_runtime,
    monkeypatch,
):
    from agentflow_core.artifacts.artifact_service import ArtifactService
    from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.utils.async_tasks import drain_background_tasks

    state = funded_agent_runtime
    agent_id = state.agent_id
    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(shared, "get_agent_registry", lambda: registry)
    db = await get_database()
    await create_tenant_tool_state().sync_system_tools_to_db(db)
    async with db.async_session_factory() as session:
        loader_id = await session.scalar(select(ToolModel.id).where(ToolModel.name == "load_skill"))
    await AgentCatalogStore(db).assign_tool_to_agent(agent_id, str(loader_id))
    principal = authenticated_principal_fixture(user_id=state.owner, tenant_name=get_current_tenant())
    calls = []
    skill_name = "preview-" + uuid4().hex[:12]
    await registry.get_agents_by_id([agent_id])
    authoring = await ConversationService.create_conversation(
        owner_user_id=state.owner, agent_id=agent_id, title="Draft source"
    )
    source_artifact = await ArtifactService.create_artifact(
        conversation_id=authoring.id,
        artifact_type="draft_skill",
        created_by_part_id="preview-source",
        content=SkillDraftContent(
            name=skill_name, description="First trigger descriptor", body="First draft body."
        ).model_dump(mode="json"),
    )

    async def provider(**kwargs):
        calls.append(kwargs)
        first = len(calls) % 2 == 1
        if first:
            assert "load_skill" in {tool["name"] for tool in kwargs["tools"]}
            output = _function_call(0, "load_skill", {"skill_name": skill_name})
        else:
            expected = "First draft body." if len(calls) == 2 else "Changed draft body."
            results = [item for item in kwargs["input"] if item.get("type") == "function_call_output"]
            assert expected in json.dumps(results[-1])
            output = [SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Preview answered.")]

        async def chunks():
            response = SimpleNamespace(
                id="resp_" + uuid4().hex,
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            for event in output:
                yield event
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    monkeypatch.setattr(litellm_transport.litellm, "aresponses", provider)
    conversation_id = None
    experiment_id = "skill-preview-" + uuid4().hex
    for description, body in (
        ("First trigger descriptor", "First draft body."),
        ("Changed trigger descriptor", "Changed draft body."),
    ):
        definition = SkillDraftContent(name=skill_name, description=description, body=body)
        preview = SkillPreviewDefinition(
            draft_id=source_artifact.id,
            agent_id=agent_id,
            content_sha256=skill_definition_sha256(definition),
            definition=definition,
        )
        response = await agent_chat_execution.execute_agent_chat(
            request=BaseAgentRequest(
                message="Use the available preview skill.",
                stream=False,
                message_id="preview_message_" + uuid4().hex,
                conversation_id=conversation_id,
            ),
            id=agent_id,
            current_user=principal,
            credentials=None,
            evaluation=EvalChatContext(
                experiment_id=experiment_id,
                proposed_setup=preview.proposed_setup(),
                private_draft_id=preview.draft_id,
                private_draft_conversation_id=authoring.id,
            ),
        )
        conversation_id = response["conversation_id"]
        await drain_background_tasks(timeout=10)
        runs = await ConversationService.list_runs(conversation_id, message_id=response["message_id"])
        assert len(runs) == 1 and runs[0].status == "completed", runs
        completed = await chat_replay.existing_chat_response_payload(
            conversation_id, response["message_id"], user_id=state.owner
        )
        assert completed["assistant_message"] == "Preview answered."
    assert len(calls) == 4
    assert "First trigger descriptor" in json.dumps(calls[0]["input"])
    assert "Changed trigger descriptor" in json.dumps(calls[2]["input"])
    assert "First trigger descriptor" not in json.dumps(calls[2]["input"])
    with pytest.raises(HTTPException) as outsider:
        await require_conversation_access(conversation_id, canonical_test_user_id("preview-outsider"))
    assert outsider.value.status_code == 404
    with pytest.raises(HTTPException) as mismatch:
        await agent_chat_execution.execute_agent_chat(
            request=BaseAgentRequest(
                message="This source belongs to another draft.",
                stream=False,
                message_id="preview_message_" + uuid4().hex,
                conversation_id=conversation_id,
            ),
            id=agent_id,
            current_user=principal,
            credentials=None,
            evaluation=EvalChatContext(
                experiment_id=experiment_id,
                proposed_setup=preview.proposed_setup(),
                private_draft_id="another-draft",
                private_draft_conversation_id=authoring.id,
            ),
        )
    assert mismatch.value.status_code == 409
    assert len(calls) == 4
    async with db.async_session_factory() as session:
        grants = (
            await session.execute(
                select(
                    ConversationGrant.grantee_type, ConversationGrant.grantee_id, ConversationGrant.access_level
                ).where(ConversationGrant.conversation_id == conversation_id, ConversationGrant.revoked_at.is_(None))
            )
        ).all()
        assert ("user", state.owner, "editor") in grants
        assert all(grantee_type == "user" for grantee_type, _, _ in grants)
        assert await session.scalar(select(SkillModel.id).where(SkillModel.name == skill_name)) is None
