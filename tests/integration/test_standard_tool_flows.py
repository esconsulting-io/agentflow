"""Custom-agent tool flows cross catalog, authorization, execution, and PostgreSQL."""

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

from botocore.exceptions import ClientError
import pytest
from sqlalchemy import text

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
from agentflow_core.catalog.agent_tool_assignment_service import AgentToolAuthorityError, require_active_run_tools
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import (
    get_auth_principal,
    get_tools,
    set_conversation_id,
    set_runtime_resources,
    set_tools,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import Agent, ArtifactModel, Attachment, SkillFile, SkillModel
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import GoalCreate
from agentflow_core.models.executable import ExecutionContext, reserve_owned_seq_block
from agentflow_core.tools.discovery import import_tool_modules
from tests.fixtures.agent_assignments import replace_agent_tools
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
async def custom_agent(requires_database):
    import_tool_modules()
    db = await get_database()
    await create_tenant_tool_state().sync_system_tools_to_db(db)
    from agentflow_core.skills.defaults import load_skill_defaults

    seeded_skill_ids = []
    seeded_artifact_ids = []
    async with db.async_session_factory() as session:
        for skill in load_skill_defaults():
            if await session.get(SkillModel, skill.id) is None:
                session.add(
                    SkillModel(
                        id=skill.id,
                        name=skill.name,
                        description=skill.description,
                        body=skill.body,
                        required_tools=skill.required_tools,
                    )
                )
                await session.flush()
                session.add(
                    SkillFile(skill_id=skill.id, path="runtime-verification.txt", content="Support file fixture")
                )
                seeded_skill_ids.append(skill.id)
        await session.commit()
    from agentflow_core.artifacts.defaults import load_artifact_defaults

    async with db.async_session_factory() as session:
        for artifact in load_artifact_defaults():
            if await session.get(ArtifactModel, artifact.id) is None:
                session.add(
                    ArtifactModel(
                        id=artifact.id,
                        name=artifact.name,
                        label=artifact.label,
                        description=artifact.description,
                        body=artifact.body,
                        icon=artifact.icon,
                    )
                )
                seeded_artifact_ids.append(artifact.id)
        await session.commit()
    agent_id = f"standard-flow-{uuid4()}"
    user_id = canonical_test_user_id(agent_id)
    set_full_context_fixture(bearer_token=None, tenant_id=get_current_tenant(), user_id=user_id, agent_id=agent_id)
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
        await session.commit()
    await replace_agent_tools(db, agent_id, [])
    conversation = await ConversationService.create_conversation(owner_user_id=user_id, agent_id=agent_id)
    set_conversation_id(conversation.id)
    try:
        agent = await AgentFactory.create_from_db(agent_id)
        yield db, agent, conversation.id, user_id
    finally:
        await ConversationService.delete_conversation(conversation.id)
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM attachments WHERE extra_metadata->>'uploaded_by_user_id' = :id"), {"id": user_id}
            )
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.execute(text("DELETE FROM user_settings WHERE user_id = :id"), {"id": user_id})
            for artifact_id in seeded_artifact_ids:
                await session.execute(text("DELETE FROM artifacts WHERE id = CAST(:id AS uuid)"), {"id": artifact_id})
            for skill_id in seeded_skill_ids:
                await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": skill_id})
            await session.commit()


async def skill_body_with_files(db, skill):
    """What ``load_skill`` returns for a skill read without ``file_path``."""
    from agentflow_core.skills import list_skill_file_entries
    from agentflow_core.skills.skill import format_skill_body_with_files

    entries = (await list_skill_file_entries(db, [skill.id]))[skill.id]
    return format_skill_body_with_files(skill.require_body(), [entry.path for entry in entries])


async def dispatch(agent, conversation_id, user_id, name, arguments, request_context=None):
    previous_tools = get_tools()
    try:
        names = agent.resolve_selected_tool_names(None, request_context=request_context)
        assert name in names
        set_tools(names)
        executor = ToolExecutor(
            tool_manager=agent.tool_manager,
            memory_manager=agent.memory_manager,
            agent_name=agent.name,
            agent_id=agent._db_agent_id,
            expected_tool_fingerprints=agent._active_tool_policy_fingerprints,
            allowed_tool_names=names,
            runtime_tool_fingerprints={
                name: fingerprint
                for name, fingerprint in getattr(agent, "_run_tool_fingerprints", {}).items()
                if name in names
            },
        )
        call_id = f"flow-{uuid4()}"
        async with standalone_conversation_writer(
            conversation_id=conversation_id,
            call_id=call_id,
            parent_call_id=None,
            user_id=user_id,
            message_id=None,
            agent_id=agent._db_agent_id,
        ) as run:
            assert run is not None
            with bind_response_root(call_id):
                # Like a real run, the dispatch writes its parts from a conversation seq block it owns.
                initial_seq, seq_block_end = await reserve_owned_seq_block(conversation_id)
                context = ExecutionContext(
                    call_id=call_id,
                    root_call_id=call_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    stream=False,
                    initial_seq=initial_seq,
                    seq_block_end=seq_block_end,
                )
                calls = [
                    {
                        "id": f"tool-{uuid4()}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                ]
                async for _ in executor.execute(tool_calls=calls, context=context, request_context=request_context):
                    pass
                messages = [item for item in context.conversation_history if item.get("role") == "tool"]
                assert len(messages) == 1
                assert await settle_conversation_run(run_id=run.id, status="completed") is None
                return messages[0]["content"]
    finally:
        set_tools(previous_tools)


async def test_new_agents_can_load_inline_visuals_and_document_specs(custom_agent):
    from agentflow_core.agents.new_agent_template import (
        default_artifact_ids_for_new_agents,
        default_skill_ids_for_new_agents,
    )
    from agentflow_core.runtime_resources.composition import runtime_resource_catalog
    from agentflow_core.tool_catalog import NEW_AGENT_DEFAULT_TOOL_NAMES
    from agentflow_core.tools.tool_service import ToolService

    db, agent, conversation_id, user_id = custom_agent
    tools = await ToolService.list_tools_by_names(sorted(NEW_AGENT_DEFAULT_TOOL_NAMES))
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session,
            agent._db_agent_id,
            tool_ids=[tool.id for tool in tools],
            skill_ids=default_skill_ids_for_new_agents(),
            artifact_ids=default_artifact_ids_for_new_agents(),
        )
        await session.commit()
    resources = await runtime_resource_catalog(db=db, agent_id=agent._db_agent_id)
    assert {artifact.name for artifact in resources.artifacts} == {"chart", "table", "report", "spreadsheet"}
    # New agents keep brand and rich-ui beside the selected artifacts' required playbooks.
    assert {skill.name for skill in resources.skills} == {
        "brand",
        "report-preparation",
        "rich-ui",
    }
    configured = await AgentFactory.create_from_db(agent._db_agent_id)
    assert {"load_skill", "load_artifact_spec"} <= set(configured.list_tools())
    assert "planning" not in configured.list_tools()
    assert "update_artifact" in configured.list_tools()
    assert "retrieval" not in configured.list_tools()
    assert "read_kb_document" not in configured.list_tools()
    for name, arguments in [
        ("load_skill", {"skill_name": "report-preparation"}),
        ("load_artifact_spec", {"name": "chart"}),
        ("load_artifact_spec", {"name": "table"}),
        ("load_artifact_spec", {"name": "report"}),
        ("load_artifact_spec", {"name": "spreadsheet"}),
    ]:
        assert isinstance(json.loads(await dispatch(configured, conversation_id, user_id, name, arguments)), str)


async def test_empty_custom_agent_recovers_conversations_with_independent_chat_search_control(custom_agent):
    db, agent, conversation_id, user_id = custom_agent
    search_off = RuntimeContext(memory_enabled=True, chat_search_enabled=False)
    search_on = RuntimeContext(memory_enabled=False, chat_search_enabled=True)
    await ConversationService.add_user_message_part(
        conversation_id=conversation_id, content="Nebula decision is cobalt.", seq=0
    )
    result = await dispatch(
        agent, conversation_id, user_id, "search_current_conversation", {"query": "Nebula"}, search_off
    )
    assert "cobalt" in result
    previous = await ConversationService.create_conversation(owner_user_id=user_id, agent_id=agent._db_agent_id)
    try:
        await ConversationService.add_user_message_part(
            conversation_id=previous.id, content="Orion decision is emerald.", seq=0
        )
        assert "search_past_conversations" not in agent.resolve_selected_tool_names(None, request_context=search_off)
        refused = json.loads(
            await dispatch(
                agent,
                conversation_id,
                user_id,
                "read_conversation",
                {"target_conversation_id": previous.id},
                search_off,
            )
        )
        assert refused["error_type"] == "CHAT_SEARCH_DISABLED"
        assert "emerald" not in json.dumps(refused)
        found = await dispatch(
            agent, conversation_id, user_id, "search_past_conversations", {"query": "Orion"}, search_on
        )
        assert "emerald" in found
        read = await dispatch(
            agent, conversation_id, user_id, "read_conversation", {"target_conversation_id": previous.id}, search_on
        )
        assert "emerald" in read
        assert "[end_of_conversation]" in read
    finally:
        await ConversationService.delete_conversation(previous.id)


async def test_custom_agent_finds_and_reads_deferred_attachment_without_write_tools(
    custom_agent, monkeypatch, tmp_path
):
    db, agent, conversation_id, user_id = custom_agent
    file_id = str(uuid4())
    content = "Evidence " * 2000 + "The verification code is turquoise."
    async with db.async_session_factory() as session:
        session.add(
            Attachment(
                id=file_id,
                conversation_id=conversation_id,
                filename="evidence.txt",
                file_type="txt",
                file_size=len(content),
                extra_metadata={
                    "uploaded_by_user_id": user_id,
                    "s3_key": "test/evidence.txt",
                    "processing_status": "ready",
                },
            )
        )
        await session.commit()

    async def download(_key):
        path = tmp_path / f"{uuid4()}.txt"
        path.write_text(content)
        return str(path)

    stored_objects: dict[str, bytes] = {}

    async def download_stored(key, *, max_bytes):  # noqa: ARG001
        if key not in stored_objects:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject")
        return stored_objects[key]

    async def upload_if_absent(content, key, *, content_type):  # noqa: ARG001
        created = key not in stored_objects
        stored_objects.setdefault(key, content)
        return created

    async def original_exists(key):
        return key == "test/evidence.txt"

    # The row predates stored text, so the first read extracts it once and stores it next to the original.
    monkeypatch.setattr(
        "agentflow_core.attachments.ingestion.get_s3_service",
        lambda _tenant: SimpleNamespace(
            download_file=download,
            download_bytes=download_stored,
            upload_bytes_if_absent=upload_if_absent,
            file_exists=original_exists,
        ),
    )
    found = await dispatch(agent, conversation_id, user_id, "search_attachments", {"query": "evidence"})
    assert file_id in found
    read = await dispatch(agent, conversation_id, user_id, "read_attachment", {"file_id": file_id})
    assert "Evidence" in read
    # A new factory instance for the following turn still has access, without adding writers.
    next_turn = await AgentFactory.create_from_db(agent._db_agent_id)
    assert {"read_attachment", "search_attachments", "get_mention_context"} <= set(next_turn.list_tools())
    assert {"write_file", "edit_file", "planning"}.isdisjoint(next_turn.list_tools())
    foreign = set_full_context_fixture(
        bearer_token=None,
        tenant_id=get_current_tenant(),
        user_id=canonical_test_user_id("foreign-reader"),
        agent_id=agent._db_agent_id,
    )
    foreign_conversation = await ConversationService.create_conversation(
        owner_user_id=foreign.user_id, agent_id=agent._db_agent_id
    )
    try:
        denied = await dispatch(
            agent, foreign_conversation.id, foreign.user_id, "read_attachment", {"file_id": file_id}
        )
        # A legitimately admitted foreign reader still cannot discover this user's attachment.
        assert json.loads(denied)["error_type"] == "NOT_FOUND"
        assert "Evidence" not in denied
    finally:
        await ConversationService.delete_conversation(foreign_conversation.id)


async def test_goal_run_tools_execute_without_persisted_grant_and_do_not_leak(custom_agent, monkeypatch):
    db, agent, conversation_id, user_id = custom_agent
    monkeypatch.setattr(
        "agentflow_core.goals.feature_policy.GOAL_FEATURE_TENANT_ALLOWLIST", frozenset({get_current_tenant()})
    )
    snapshot = await GoalService.create_goal(
        GoalCreate(
            conversation_id=conversation_id,
            objective="Verify runtime tool attachment",
            created_by_user_id=user_id,
            actor_type="user",
            actor_id=user_id,
        )
    )
    prepared = await agent.with_runtime_tool_catalog()
    context = RuntimeContext(memory_enabled=True, goal_mode_active=True)
    names = prepared.resolve_selected_tool_names(None, request_context=context)
    assert "load_skill" in names
    from agentflow_core.runtime_resources.skills import list_runtime_skills

    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
    loaded = await dispatch(
        prepared, conversation_id, user_id, "load_skill", {"skill_name": "goal-management"}, context
    )
    from agentflow_core.skills.defaults import skill_id_for
    from agentflow_core.skills.skill import get_skill_by_id

    goal_skill = await get_skill_by_id(db, UUID(skill_id_for("goal-management")), include_unavailable=False)
    assert goal_skill is not None
    assert json.loads(loaded) == await skill_body_with_files(db, goal_skill)
    assert [
        skill.name for skill in await list_runtime_skills(db=db, agent_id=agent._db_agent_id, goal_mode_active=True)
    ] == ["goal-management"]
    with pytest.raises(ValueError, match="scope excludes"):
        await list_runtime_skills(db=db, agent_id=agent._db_agent_id, goal_mode_active=True, scope=[])
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM agent_skills WHERE agent_id = :id"), {"id": agent._db_agent_id}
            )
            == 0
        )
    # Old installations may retain a saved goal skill. It still cannot enter
    # an ordinary run's catalog after the default policy changes.
    from agentflow_core.skills.defaults import skill_id_for

    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent._db_agent_id, skill_ids=[skill_id_for("goal-management")]
        )
        await session.commit()
    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
    assert "update_goal_journal" in names
    assert "update_goal_journal" not in agent.list_tools()
    assert "update_goal_journal" not in prepared.resolve_selected_tool_names(
        None, request_context=RuntimeContext(memory_enabled=True)
    )
    with pytest.raises(ValueError, match="excluded by selected_tools"):
        prepared.resolve_selected_tool_names([], request_context=context)
    result = await dispatch(
        prepared,
        conversation_id,
        user_id,
        "update_goal_journal",
        {"summary": "Record verified progress", "journal": "Verified automatic tool availability."},
        context,
    )
    assert '"result": "journal_updated"' in result
    refreshed = await GoalService.get_goal(snapshot.goal.id)
    assert refreshed.goal.extra_metadata["goal_journal"] == "Verified automatic tool availability."
    async with db.async_session_factory() as session:
        count = await session.scalar(
            text(
                "SELECT count(*) FROM agent_tools at JOIN tools t ON t.id = at.tool_id WHERE at.agent_id = :id "
                "AND t.name = 'update_goal_journal' AND at.archived_at IS NULL"
            ),
            {"id": agent._db_agent_id},
        )
    assert count == 0
    expected = {"update_goal_journal": prepared._run_tool_fingerprints["update_goal_journal"]}
    await require_active_run_tools(db, agent._db_agent_id, expected)
    async with db.async_session_factory() as session:
        original_config = await session.scalar(
            text("SELECT configuration FROM tools WHERE name = 'update_goal_journal'")
        )
        await session.execute(
            text(
                "UPDATE tools SET configuration = configuration || CAST(:patch AS jsonb) "
                "WHERE name = 'update_goal_journal'"
            ),
            {"patch": json.dumps({"require_approval": True})},
        )
        await session.commit()
    try:
        with pytest.raises(AgentToolAuthorityError, match="update_goal_journal"):
            await require_active_run_tools(db, agent._db_agent_id, expected)
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE tools SET configuration = CAST(:config AS jsonb) WHERE name = 'update_goal_journal'"),
                {"config": json.dumps(original_config)},
            )
            await session.commit()
    try:
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET available = false WHERE name = 'update_goal_journal'"))
            await session.commit()
        with pytest.raises(AgentToolAuthorityError, match="update_goal_journal"):
            await dispatch(
                prepared,
                conversation_id,
                user_id,
                "update_goal_journal",
                {"summary": "Must be rejected", "journal": "Must be rejected."},
                context,
            )
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET available = true WHERE name = 'update_goal_journal'"))
            await session.commit()


async def test_event_discovery_is_assignable_without_enabling_goal_state(custom_agent, monkeypatch):
    from agentflow_core.tools.tool_service import ToolService

    db, agent, _conversation_id, _user_id = custom_agent
    monkeypatch.setattr(
        "agentflow_core.goals.feature_policy.GOAL_FEATURE_TENANT_ALLOWLIST", frozenset({"other-tenant"})
    )
    rows = await ToolService.list_tools_by_names(["search_workflow_events"])
    await replace_agent_tools(db, agent._db_agent_id, [row.id for row in rows])
    assigned = await AgentFactory.create_from_db(agent._db_agent_id)
    prepared = await assigned.with_runtime_tool_catalog()
    names = prepared.resolve_selected_tool_names(None, request_context=RuntimeContext(memory_enabled=True))
    assert "search_workflow_events" in names
    assert {"start_goal", "update_goal", "wait_until"}.isdisjoint(names)

    await replace_agent_tools(db, agent._db_agent_id, [])
    unassigned = await AgentFactory.create_from_db(agent._db_agent_id)
    prepared = await unassigned.with_runtime_tool_catalog()
    assert "search_workflow_events" not in prepared.resolve_selected_tool_names(
        None, request_context=RuntimeContext(memory_enabled=True)
    )
    assert "search_workflow_events" in prepared.resolve_selected_tool_names(
        None, request_context=RuntimeContext(memory_enabled=True, goal_mode_active=True)
    )


async def test_assigned_goal_tools_cannot_be_filtered_out_of_an_active_goal_run(custom_agent):
    from agentflow_core.tool_catalog import GOAL_RUNTIME_TOOL_NAMES
    from agentflow_core.tools.tool_service import ToolService

    db, agent, _conversation_id, _user_id = custom_agent
    rows = await ToolService.list_tools_by_names(sorted(GOAL_RUNTIME_TOOL_NAMES))
    await replace_agent_tools(db, agent._db_agent_id, [row.id for row in rows])
    assigned = await AgentFactory.create_from_db(agent._db_agent_id)
    prepared = await assigned.with_runtime_tool_catalog()
    with pytest.raises(ValueError, match="excluded by selected_tools"):
        prepared.resolve_selected_tool_names(
            [], request_context=RuntimeContext(memory_enabled=True, goal_mode_active=True)
        )


async def test_canvas_playbooks_are_derived_and_preserve_explicit_template_choices(custom_agent):
    from agentflow_core.runtime_resources.skills import list_runtime_skills
    from agentflow_core.skills.defaults import skill_id_for

    db, agent, conversation_id, user_id = custom_agent
    canvas = skill_id_for("html-canvas")
    motion = skill_id_for("motion-html-canvas")
    template = skill_id_for("html-template-registry")
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent._db_agent_id, skill_ids=[canvas]
        )
        await session.commit()
    assert {skill.name for skill in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == {
        "html-canvas",
        "html-template-registry",
    }
    denied_principal = authenticated_principal_fixture(
        user_id=user_id,
        tenant_name=get_current_tenant(),
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "test-account"},),
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "registered": True,
                        "strategy": "catalog",
                        "resourceType": "skill",
                        "resourceId": canvas,
                        "bindingAction": "remove",
                        "enabled": False,
                        "scopeType": "hq_account",
                        "scopeId": "test-account",
                    }
                ]
            }
        },
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id=get_current_tenant(),
        user_id=user_id,
        agent_id=agent._db_agent_id,
        auth_principal=denied_principal,
    )
    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
    set_full_context_fixture(
        bearer_token=None, tenant_id=get_current_tenant(), user_id=user_id, agent_id=agent._db_agent_id
    )
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent._db_agent_id, skill_ids=[canvas, motion]
        )
        await session.commit()
    assigned_agent = await AgentFactory.create_from_db(agent._db_agent_id)
    skills = await list_runtime_skills(db=db, agent_id=agent._db_agent_id)
    assert {skill.name for skill in skills} == {"html-canvas", "motion-html-canvas", "html-template-registry"}
    content = await dispatch(
        assigned_agent, conversation_id, user_id, "load_skill", {"skill_name": "html-template-registry"}
    )
    from agentflow_core.skills.defaults import skill_id_for
    from agentflow_core.skills.skill import get_skill_by_id

    template_skill = await get_skill_by_id(db, UUID(skill_id_for("html-template-registry")), include_unavailable=False)
    assert template_skill is not None
    assert json.loads(content) == await skill_body_with_files(db, template_skill)
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent._db_agent_id, skill_ids=[motion]
        )
        await session.commit()
    # HEAD's html-template-registry declares required_artifacts: html_canvas, whose playbook joins with it.
    assert {skill.name for skill in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == {
        "motion-html-canvas",
        "html-template-registry",
        "html-canvas",
    }
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, agent._db_agent_id, skill_ids=[])
        await session.commit()
    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent._db_agent_id, skill_ids=[template]
        )
        await session.commit()
    assert [skill.name for skill in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)] == [
        "html-canvas",
        "html-template-registry",
    ]


@pytest.mark.parametrize(
    ("tool_name", "playbook", "expected"),
    [
        ("planning", "planning", {"planning"}),
    ],
)
async def test_selected_tool_includes_loadable_playbooks_without_persisting_skill_roots(
    custom_agent, tool_name, playbook, expected
):
    from agentflow_core.runtime_resources.skills import list_runtime_skills
    from agentflow_core.skills.defaults import skill_id_for
    from agentflow_core.skills.skill import get_skill_by_id
    from agentflow_core.tools.tool_service import ToolService

    db, agent, conversation_id, user_id = custom_agent
    tool = (await ToolService.list_tools_by_names([tool_name]))[0]
    await replace_agent_tools(db, agent._db_agent_id, [tool.id])
    configured = await AgentFactory.create_from_db(agent._db_agent_id)
    assert "load_skill" in configured.list_tools()
    assert {s.name for s in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == expected
    content = await dispatch(configured, conversation_id, user_id, "load_skill", {"skill_name": playbook})
    skill = await get_skill_by_id(db, UUID(skill_id_for(playbook)), include_unavailable=False)
    assert skill is not None
    assert json.loads(content) == await skill_body_with_files(db, skill)
    from agentflow_core.runtime_resources.artifacts import list_runtime_artifacts

    outputs = await list_runtime_artifacts(db=db, agent_id=agent._db_agent_id)
    assert [output.name for output in outputs] == {
        "planning": ["draft_plan"],
    }[tool_name]
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM agent_artifacts WHERE agent_id = :id"), {"id": agent._db_agent_id}
            )
            == 0
        )
    # Explicit narrowing cannot be widened by tool dependencies.
    with pytest.raises(ValueError, match="scope excludes"):
        await list_runtime_skills(db=db, agent_id=agent._db_agent_id, scope=[])
    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id, tool_names=frozenset()) == []
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM agent_skills WHERE agent_id = :id"), {"id": agent._db_agent_id}
            )
            == 0
        )
    await replace_agent_tools(db, agent._db_agent_id, [])
    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
    assert "load_skill" not in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()
    # Selecting the playbook in the opposite direction supplies its tool and
    # removing an explicit tool root cannot remove the explicitly chosen skill.
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent._db_agent_id, skill_ids=[skill_id_for(playbook)], tool_ids=[tool.id]
        )
        await session.commit()
    # Both roots selected in one save remain independent in either removal direction.
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, agent._db_agent_id, skill_ids=[])
        await session.commit()
    assert tool_name in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()
    assert {s.name for s in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == expected
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent._db_agent_id, skill_ids=[skill_id_for(playbook)]
        )
        await session.commit()
    await replace_agent_tools(db, agent._db_agent_id, [])
    assert {s.name for s in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == expected
    assert tool_name in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()


async def test_workflow_skill_tools_include_their_own_playbooks(custom_agent):
    from agentflow_core.runtime_resources.skills import list_runtime_skills

    db, agent, conversation_id, user_id = custom_agent
    skill_id = str(uuid4())
    async with db.async_session_factory() as session:
        session.add(
            SkillModel(
                id=skill_id,
                name=f"workflow-{skill_id}",
                description="Planning workflow",
                required_tools=["planning"],
            )
        )
        await session.commit()
    try:
        await AgentCatalogStore(db).assign_skill(agent._db_agent_id, skill_id)
        assert {s.name for s in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == {
            f"workflow-{skill_id}",
            "planning",
        }
        configured = await AgentFactory.create_from_db(agent._db_agent_id)
        from agentflow_core.skills.defaults import skill_id_for
        from agentflow_core.skills.skill import get_skill_by_id

        planning = await get_skill_by_id(db, UUID(skill_id_for("planning")), include_unavailable=False)
        assert planning is not None
        assert json.loads(
            await dispatch(configured, conversation_id, user_id, "load_skill", {"skill_name": "planning"})
        ) == await skill_body_with_files(db, planning)
        await AgentCatalogStore(db).unassign_skill(agent._db_agent_id, skill_id)
        assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
        assert "planning" not in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": skill_id})
            await session.commit()


@pytest.mark.parametrize(
    ("owner", "playbook", "added_tool", "added_playbooks"),
    [("planning", "planning", "calculator", set()), ("report", "report-preparation", "planning", {"planning"})],
)
async def test_playbook_requirement_changes_reconcile_indirect_consumers(
    custom_agent, owner, playbook, added_tool, added_playbooks
):
    from agentflow_core.runtime_resources.skills import list_runtime_skills
    from agentflow_core.skills.defaults import skill_id_for
    from agentflow_core.skills.skill import get_skill_by_id
    from agentflow_core.tools.tool_service import ToolService

    db, agent, _conversation_id, _user_id = custom_agent
    if owner == "planning":
        planner = (await ToolService.list_tools_by_names(["planning"]))[0]
        await replace_agent_tools(db, agent._db_agent_id, [planner.id])
    else:
        from agentflow_core.artifacts.catalog import get_artifact

        output = await get_artifact(db, owner)
        assert output is not None
        async with db.async_session_factory() as session:
            await AgentCatalogStore(db).replace_agent_assignments_in_session(
                session, agent._db_agent_id, artifact_ids=[output.id]
            )
            await session.commit()
    skill = await get_skill_by_id(db, UUID(skill_id_for(playbook)), include_unavailable=False)
    assert skill is not None
    original = sorted(skill.required_tools)
    try:
        await ContentCatalogStore(db).update_db_skill(skill.id, required_tools=[*original, added_tool])
        configured = await AgentFactory.create_from_db(agent._db_agent_id)
        assert added_tool in configured.list_tools()
        assert {s.name for s in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == {
            playbook,
            *added_playbooks,
        }
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM agent_skills WHERE agent_id = :id"), {"id": agent._db_agent_id}
                )
                == 0
            )
    finally:
        await ContentCatalogStore(db).update_db_skill(skill.id, required_tools=original)
    assert added_tool not in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()


@pytest.mark.parametrize(
    ("artifact_name", "tool_name", "skill_name"),
    [
        ("html_canvas", "load_artifact_spec", "html-canvas"),
        ("motion_html_canvas", "load_artifact_spec", "motion-html-canvas"),
        ("draft_plan", "planning", "planning"),
        ("report", "load_artifact_spec", "report-preparation"),
        ("draft_skill", "load_artifact_spec", "skill-authoring"),
    ],
)
async def test_artifact_selection_loads_dependencies_and_releases_only_implicit_resources(
    custom_agent, artifact_name, tool_name, skill_name
):
    """An output selection works end to end without turning its dependencies into saved choices."""
    from agentflow_core.artifacts.catalog import get_artifact
    from agentflow_core.runtime_resources.artifacts import list_runtime_artifacts, tool_artifact_spec
    from agentflow_core.runtime_resources.skills import list_runtime_skills
    from agentflow_core.skills.defaults import skill_id_for
    from agentflow_core.tools.runtime_context import build_tool_runtime_context

    db, agent, conversation_id, user_id = custom_agent
    artifact = await get_artifact(db, artifact_name)
    assert artifact is not None
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent._db_agent_id, artifact_ids=[artifact.id]
        )
        await session.commit()
    if artifact_name == "draft_skill":
        # Core has no built-in admin gate on authoring resources (an extension resource policy may add one,
        # #1884); the draft is exercised as an admin, as the authoring UI does.
        set_full_context_fixture(
            bearer_token=None,
            tenant_id=get_current_tenant(),
            user_id=user_id,
            agent_id=agent._db_agent_id,
            auth_principal=authenticated_principal_fixture(
                user_id=user_id, tenant_name=get_current_tenant(), token_scopes=("agentflow:admin",)
            ),
        )
    configured = await AgentFactory.create_from_db(agent._db_agent_id)
    assert tool_name in configured.list_tools()
    assert skill_name in {skill.name for skill in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)}
    assert artifact_name in {output.name for output in await list_runtime_artifacts(db=db, agent_id=agent._db_agent_id)}
    if artifact_name == "draft_plan":
        assert artifact_name not in await configured.bind_runtime_artifact_types(RuntimeContext(memory_enabled=True))
    else:
        assert artifact_name in await configured.bind_runtime_artifact_types(RuntimeContext(memory_enabled=True))
        body = await dispatch(configured, conversation_id, user_id, "load_artifact_spec", {"name": artifact_name})
        spec = json.loads(body)
        assert f"XML tag: {artifact_name}" in spec
        assert artifact.body in spec
    # The checks below read the agent's composition outside that bound run.
    set_runtime_resources(None)
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM agent_skills WHERE agent_id = :id"), {"id": agent._db_agent_id}
            )
            == 0
        )
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, agent._db_agent_id, artifact_ids=[])
        await session.commit()
    assert await list_runtime_artifacts(db=db, agent_id=agent._db_agent_id) == []
    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
    assert tool_name not in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()
    # An independently selected playbook retains its output when the artifact root is removed.
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent._db_agent_id, skill_ids=[skill_id_for(skill_name)], artifact_ids=[artifact.id]
        )
        await session.commit()
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, agent._db_agent_id, artifact_ids=[])
        await session.commit()
    configured = await AgentFactory.create_from_db(agent._db_agent_id)
    await configured.bind_runtime_artifact_types(RuntimeContext(memory_enabled=True))
    try:
        runtime = build_tool_runtime_context(call_id="skill-only", agent_id=agent._db_agent_id)
        spec = await tool_artifact_spec(db, runtime, artifact_name)
        assert spec is not None and spec.id == artifact.id
    finally:
        set_runtime_resources(None)


async def test_unsaved_artifact_preview_composes_the_real_catalog_without_writing_grants(custom_agent):
    from agentflow_core.app.endpoints.prompts import AgentPromptPreviewDefinition, _build_draft_preview_agent
    from agentflow_core.artifacts.catalog import get_artifact
    from agentflow_core.context.tool_context import get_auth_principal

    db, agent, _conversation_id, _user_id = custom_agent
    canvas = await get_artifact(db, "html_canvas")
    assert canvas is not None
    preview, blocks = await _build_draft_preview_agent(
        AgentPromptPreviewDefinition(
            name="UnsavedDraft",
            description="Draft canvas",
            voice="professional",
            style="balanced",
            verbosity="low",
            tool_ids=[],
            knowledge_base_ids=[],
            skill_ids=[],
            artifact_type_ids=[canvas.id],
        ),
        agent_id="prospective:test",
        current_user=get_auth_principal(),
        memory_enabled=True,
    )
    assert {"load_skill", "load_artifact_spec"}.issubset(preview.list_tools())
    assert "<name>html-canvas</name>" in blocks["available_skills"]
    assert "<name>html-template-registry</name>" in blocks["available_skills"]
    assert "<name>html_canvas</name>" in blocks["available_artifacts"]
    async with db.async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM agents WHERE id = 'prospective:test'")) == 0
    assert agent.list_tools() == (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()


async def test_agent_lab_accepts_derived_resource_ids_and_rejects_incomplete_run_scopes(custom_agent, monkeypatch):
    from fastapi import HTTPException

    from agentflow_core.app import candidate_config
    from agentflow_core.app.endpoints import agent_lab
    from agentflow_core.models.candidate_config_overrides import CandidateConfigOverrides
    from agentflow_core.runtime_resources.composition import runtime_resource_catalog
    from agentflow_core.tools.tool_service import ToolService

    db, agent, _conversation_id, _user_id = custom_agent
    planner = (await ToolService.list_tools_by_names(["planning"]))[0]
    await replace_agent_tools(db, agent._db_agent_id, [planner.id])
    resources = await runtime_resource_catalog(db=db, agent_id=agent._db_agent_id)
    assert [artifact.name for artifact in resources.artifacts] == ["draft_plan"]
    assert [skill.name for skill in resources.skills] == ["planning"]

    async def resolve_model(*_args, **_kwargs):
        return SimpleNamespace(model="openai/gpt-5.4-mini", policy=SimpleNamespace(mode="platform"))

    monkeypatch.setattr(candidate_config, "resolve_tenant_model", resolve_model)
    config = CandidateConfigOverrides(
        skills=[skill.id for skill in resources.skills],
        artifacts=[artifact.id for artifact in resources.artifacts],
        runtime_overrides={"model": "openai/gpt-5.4-mini"},
    )
    resolved = await agent_lab.resolve_candidate_overrides(
        config,
        db=db,
        agent_id=agent._db_agent_id,
        tenant_id=get_current_tenant(),
        principal=get_auth_principal(),
    )
    assert resolved.skills == config.skills
    assert resolved.artifacts == config.artifacts
    with pytest.raises(HTTPException) as error:
        await agent_lab.resolve_candidate_overrides(
            config.model_copy(update={"artifacts": []}),
            db=db,
            agent_id=agent._db_agent_id,
            tenant_id=get_current_tenant(),
            principal=get_auth_principal(),
        )
    assert error.value.status_code == 422
    assert error.value.detail == "Run artifact scope excludes required artifact dependencies"


@pytest.mark.parametrize(
    ("kind", "name"),
    [("artifact", "report"), ("artifact", "html_canvas"), ("artifact", "podcast_episode"), ("skill", "planning")],
)
async def test_independent_resources_reject_tool_scopes_missing_prerequisites(custom_agent, monkeypatch, kind, name):
    from fastapi import HTTPException

    from agentflow_core.app import candidate_config
    from agentflow_core.app.endpoints import agent_lab
    from agentflow_core.artifacts.defaults import artifact_id_for
    from agentflow_core.catalog_authoring.agent_catalog_store import attach_agent_resource_with_required_tools
    from agentflow_core.models.candidate_config_overrides import CandidateConfigOverrides
    from agentflow_core.runtime_resources.composition import runtime_resource_catalog
    from agentflow_core.skills.defaults import skill_id_for

    db, agent, _conversation_id, _user_id = custom_agent
    resource_id = artifact_id_for(name) if kind == "artifact" else skill_id_for(name)
    await attach_agent_resource_with_required_tools(db, agent._db_agent_id, resource_type=kind, resource_id=resource_id)
    configured = await AgentFactory.create_from_db(agent._db_agent_id)
    resources = await runtime_resource_catalog(db=db, agent_id=agent._db_agent_id)
    assert "load_skill" in resources.tool_names
    tools = frozenset(configured.list_tools())
    assert resources.tool_names <= tools
    passive = await runtime_resource_catalog(db=db, agent_id=agent._db_agent_id, tool_names=frozenset())
    assert passive.skills == []
    assert passive.artifacts == []
    assert passive.tool_names == frozenset()
    for missing in sorted(resources.tool_names):
        with pytest.raises(ValueError, match=f"Run tool scope excludes required tool dependencies: {missing}$"):
            await runtime_resource_catalog(
                db=db,
                agent_id=agent._db_agent_id,
                tool_names=tools - {missing},
                artifact_scope=[resource_id] if kind == "artifact" else None,
                skill_scope=[resource_id] if kind == "skill" else None,
            )

    async def resolve_model(*_args, **_kwargs):
        return SimpleNamespace(model="openai/gpt-5.4-mini", policy=SimpleNamespace(mode="platform"))

    monkeypatch.setattr(candidate_config, "resolve_tenant_model", resolve_model)
    with pytest.raises(HTTPException) as error:
        await agent_lab.resolve_candidate_overrides(
            CandidateConfigOverrides(
                selected_tools=[],
                artifacts=[resource_id] if kind == "artifact" else None,
                skills=[resource_id] if kind == "skill" else None,
            ),
            db=db,
            agent_id=agent._db_agent_id,
            tenant_id=get_current_tenant(),
            principal=get_auth_principal(),
        )
    assert error.value.status_code == 422
    assert error.value.detail == (
        "Run tool scope excludes required tool dependencies: " + ", ".join(sorted(resources.tool_names))
    )


@pytest.mark.parametrize("required_tool", ["retrieval", "ask_question", "update_goal_journal"])
async def test_runtime_gates_hide_passive_skills_without_changing_assignments(custom_agent, required_tool):
    from agentflow_core.execution.runtime_context import AgentInvocationMode
    from agentflow_core.runtime_resources.composition import runtime_resource_catalog

    db, agent, _conversation_id, _user_id = custom_agent
    skill_id = uuid4()
    async with db.async_session_factory() as session:
        session.add(
            SkillModel(
                id=skill_id,
                name=f"gated-{skill_id}",
                description="Synthetic playbook requiring a runtime-gated tool",
                required_tools=[required_tool, "calculator"],
            )
        )
        await session.commit()
    try:
        await AgentCatalogStore(db).assign_skill(agent._db_agent_id, str(skill_id))
        configured = await AgentFactory.create_from_db(agent._db_agent_id)
        context = RuntimeContext(
            memory_enabled=True,
            knowledge_bases=[],
            agent_invocation_mode=AgentInvocationMode.DELEGATED,
            interactive_client=False,
        )
        visible_tools = frozenset(configured.resolve_selected_tool_names(None, request_context=context))
        assert required_tool not in visible_tools
        assert "calculator" in visible_tools
        resources = await runtime_resource_catalog(db=db, agent_id=agent._db_agent_id, tool_names=visible_tools)
        assert resources.skills == []
        assert resources.artifacts == []
        assert resources.tool_names == frozenset()
        assert resources.unavailable_tool_names == frozenset()
        assert required_tool in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agent_skills WHERE skill_id = :id"), {"id": skill_id})
            await session.execute(text("DELETE FROM skills WHERE id = :id"), {"id": skill_id})
            await session.commit()


async def test_sdk_resource_scope_rejection_precedes_guardrails_and_memory(custom_agent, monkeypatch):
    from agentflow_core.models.executable import EventType
    from agentflow_core.tools.tool_service import ToolService

    db, agent, _conversation_id, _user_id = custom_agent
    planner = (await ToolService.list_tools_by_names(["planning"]))[0]
    await replace_agent_tools(db, agent._db_agent_id, [planner.id])
    configured = await AgentFactory.create_from_db(agent._db_agent_id)
    reached_model_work = []

    async def unexpected_model_work(*_args, **_kwargs):
        reached_model_work.append(True)
        raise AssertionError("Incompatible resource scope reached model work")

    monkeypatch.setattr(configured, "_resolve_and_enforce_prompt_guardrails", unexpected_model_work)
    monkeypatch.setattr(configured.memory_manager, "compact_history", unexpected_model_work)
    events = [
        event
        async for event in configured.run(
            input="Test an explicitly incompatible resource scope",
            stream=False,
            selected_tools=["planning"],
            request_context=RuntimeContext(
                memory_enabled=True, prepared_runtime_prompt_block_names=["already-prepared"]
            ),
        )
    ]
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    assert errors[0]["error_type"] == "ResourceCompositionError"
    assert errors[0]["error_category"] == "validation_error"
    assert errors[0]["retryable"] is False
    assert errors[0]["error_message"] == ("Run tool scope excludes required tool dependencies: load_skill")
    assert reached_model_work == []


@pytest.mark.parametrize(("mutation", "independent_updater"), [("pause", False), ("delete", True)])
async def test_implicit_sdk_tools_follow_playbook_pause_delete_and_restoration(
    custom_agent, monkeypatch, mutation, independent_updater
):
    from agentflow_core.artifacts.defaults import artifact_id_for
    from agentflow_core.execution.runtime_context import AgentInvocationMode
    from agentflow_core.models.executable import EventType
    from agentflow_core.runtime_resources.composition import runtime_resource_catalog
    from agentflow_core.tools.tool_service import ToolService

    db, agent, _conversation_id, _user_id = custom_agent
    planning = await ContentCatalogStore(db).get_db_skill(name="planning", include_unavailable=True)
    assert planning is not None
    planning_tool = (await ToolService.list_tools_by_names(["planning"]))[0]
    updater_tool = (await ToolService.list_tools_by_names(["update_artifact"]))[0]
    await AgentCatalogStore(db).assign_tool_to_agent(agent._db_agent_id, planning_tool.id)
    shared_skills = {"report-preparation"} if mutation == "pause" else set()
    shared_artifacts = {"report"} if mutation == "pause" else set()
    if shared_artifacts:
        await AgentCatalogStore(db).assign_artifact(agent._db_agent_id, artifact_id_for("report"))
    # An independently selected companion is not removed by hiding its producer.
    if independent_updater:
        await AgentCatalogStore(db).assign_tool_to_agent(agent._db_agent_id, updater_tool.id)
    captured = []

    async def capture_model_boundary(model_tools):
        resources = await runtime_resource_catalog(
            db=db, agent_id=agent._db_agent_id, tool_names=get_tools(), omit_unavailable_producers=True
        )
        captured.append(
            (
                frozenset(model_tools),
                {skill.name for skill in resources.skills},
                {artifact.name for artifact in resources.artifacts},
            )
        )

    async def run_sdk(*, selected_tools=None):
        configured = await AgentFactory.create_from_db(agent._db_agent_id)
        original_prepare = configured._prepare_run

        async def capture_prepared_run(*args, **kwargs):
            run_state = await original_prepare(*args, **kwargs)
            model_tools = configured._tool_names_from_definitions(run_state.tools)
            assert model_tools == get_tools()
            assert run_state.allowed_artifact_types == frozenset(shared_artifacts)
            await capture_model_boundary(model_tools)
            return run_state

        monkeypatch.setattr(configured, "_prepare_run", capture_prepared_run)
        return [
            event
            async for event in configured.run(
                input="An unrelated ordinary request",
                max_turns=0,
                stream=False,
                selected_tools=selected_tools,
                request_context=RuntimeContext(
                    memory_enabled=True,
                    agent_invocation_mode=AgentInvocationMode.DIRECT,
                    prepared_runtime_prompt_block_names=["already-prepared"],
                ),
            )
        ]

    async def restore_playbook():
        await ContentCatalogStore(db).upsert_db_skill(
            id=planning["id"],
            name="planning",
            description=planning["description"],
            body=planning["body"],
            tags=planning["tags"],
            frontmatter=planning["frontmatter"],
            required_tools=planning["required_tools"],
            required_artifacts=planning["required_artifacts"],
            is_system_skill=planning["is_system_skill"],
        )
        await ContentCatalogStore(db).update_db_skill(planning["id"], available=planning["available"])

    try:
        if mutation == "pause":
            await ContentCatalogStore(db).update_db_skill(planning["id"], available=False)
        else:
            assert await ContentCatalogStore(db).delete_db_skill(planning["id"])
        metadata = await runtime_resource_catalog(db=db, agent_id=agent._db_agent_id, omit_unavailable_producers=True)
        assert {skill.name for skill in metadata.skills} == shared_skills
        assert {artifact.name for artifact in metadata.artifacts} == shared_artifacts
        events = await run_sdk()
        assert [event.content for event in events if event.type == EventType.ERROR] == []
        assert len(captured) == 1
        tools, skills, artifacts = captured[-1]
        assert "planning" not in tools
        # The ordinary editor remains available for independently assigned artifacts.
        assert ("update_artifact" in tools) is (independent_updater or bool(shared_artifacts))
        # The saved producer selection is durable while it is unavailable at runtime.
        assert "planning" in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()
        await restore_playbook()
        events = await run_sdk()
        assert [event.content for event in events if event.type == EventType.ERROR] == []
        tools, skills, artifacts = captured[-1]
        assert {"planning", "update_artifact", "load_skill"} <= tools
        assert skills == {"planning", *shared_skills}
        assert artifacts == {"draft_plan", *shared_artifacts}
    finally:
        await restore_playbook()


async def test_derived_resources_cannot_bypass_catalog_ownership(custom_agent):
    """An assigned creator cannot read a playbook or output owned by another scope."""
    from agentflow_core.runtime_resources.composition import runtime_resource_catalog
    from agentflow_core.tools.tool_service import ToolService

    db, agent, _conversation_id, _user_id = custom_agent
    planner = (await ToolService.list_tools_by_names(["planning"]))[0]
    await replace_agent_tools(db, agent._db_agent_id, [planner.id])
    owner = json.dumps({"provider": "external", "scope_type": "account", "scope_id": "sibling"})
    for table, name, kind in [("skills", "planning", "skill"), ("artifacts", "draft_plan", "artifact")]:
        try:
            async with db.async_session_factory() as session:
                await session.execute(
                    text(f"UPDATE {table} SET owner_scope = CAST(:owner AS jsonb) WHERE name = :name"),
                    {"owner": owner, "name": name},
                )
                await session.commit()
            with pytest.raises(ValueError, match=f"Required {kind} is missing or disabled: {name}"):
                await runtime_resource_catalog(db=db, agent_id=agent._db_agent_id)
        finally:
            async with db.async_session_factory() as session:
                await session.execute(text(f"UPDATE {table} SET owner_scope = NULL WHERE name = :name"), {"name": name})
                await session.commit()
    resources = await runtime_resource_catalog(db=db, agent_id=agent._db_agent_id)
    assert [skill.name for skill in resources.skills] == ["planning"]
    assert [artifact.name for artifact in resources.artifacts] == ["draft_plan"]
