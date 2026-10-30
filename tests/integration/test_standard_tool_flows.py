"""Custom-agent tool flows cross catalog, authorization, execution, and PostgreSQL."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from framework.agents.agent_factory import AgentFactory
from framework.agents.tool_executor import ToolExecutor
from framework.context.tool_context import set_conversation_id, set_tools
from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import Agent, Attachment, SkillFile, SkillModel
from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GoalCreate
from framework.models.executable import ExecutionContext
from framework.registry import TenantToolState
from framework.services.agent_tool_assignment_service import AgentToolAuthorityError
from framework.services.conversation_service import ConversationService
from framework.services.goal_service import GoalService
from framework.services.run_tool_catalog import require_active_run_tools
from framework.tools.discovery import import_internal_tool_modules, import_tool_modules
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
async def custom_agent(requires_database):
    import_internal_tool_modules()
    import_tool_modules()
    db = await get_database()
    await TenantToolState().sync_system_tools_to_db(db)
    from framework.skills.defaults import load_skill_defaults

    seeded_skill_ids = []
    async with db.async_session_factory() as session:
        for skill in load_skill_defaults():
            if skill.name not in {
                "goal-management",
                "html-canvas",
                "motion-html-canvas",
                "html-template-registry",
                "podcast-production",
                "planning",
            }:
                continue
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
    agent_id = f"standard-flow-{uuid4()}"
    user_id = canonical_test_user_id(agent_id)
    set_full_context_fixture(bearer_token=None, tenant_id=get_current_tenant(), user_id=user_id, agent_id=agent_id)
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
        await session.commit()
    await db.replace_agent_tool_assignments(agent_id, [])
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
            for skill_id in seeded_skill_ids:
                await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": skill_id})
            await session.commit()


async def dispatch(agent, conversation_id, user_id, name, arguments, request_context=None):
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
    context = ExecutionContext(
        call_id=call_id,
        root_call_id=call_id,
        conversation_id=conversation_id,
        user_id=user_id,
        stream=False,
    )
    calls = [
        {"id": f"tool-{uuid4()}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
    ]
    async for _ in executor.execute(tool_calls=calls, context=context, request_context=request_context):
        pass
    messages = [item for item in context.conversation_history if item.get("role") == "tool"]
    assert len(messages) == 1
    return messages[0]["content"]


async def test_empty_custom_agent_recovers_current_and_past_conversations_with_memory_off(custom_agent):
    db, agent, conversation_id, user_id = custom_agent
    from framework.services.settings_service import SettingsPatch, SettingsService

    await SettingsService().update_settings(
        user_id, SettingsPatch.model_validate({"capabilities": {"memoryEnabled": False}})
    )
    await ConversationService.add_user_message_part(
        conversation_id=conversation_id, content="Nebula decision is cobalt.", seq=0
    )
    result = await dispatch(agent, conversation_id, user_id, "search_current_conversation", {"query": "Nebula"})
    assert "cobalt" in result
    previous = await ConversationService.create_conversation(owner_user_id=user_id, agent_id=agent._db_agent_id)
    try:
        await ConversationService.add_user_message_part(
            conversation_id=previous.id, content="Orion decision is emerald.", seq=0
        )
        found = await dispatch(agent, conversation_id, user_id, "search_past_conversations", {"query": "Orion"})
        assert "emerald" in found
        read = await dispatch(
            agent, conversation_id, user_id, "read_conversation", {"target_conversation_id": previous.id}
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
                file_path="test/evidence.txt",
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

    monkeypatch.setattr(
        "framework.attachments.ingestion.get_s3_service", lambda _tenant: SimpleNamespace(download_file=download)
    )
    found = await dispatch(agent, conversation_id, user_id, "search_attachments", {"query": "evidence"})
    assert file_id in found
    read = await dispatch(agent, conversation_id, user_id, "read_file", {"path": file_id})
    assert "Evidence" in read
    # A new factory instance for the following turn still has access, without adding writers.
    next_turn = await AgentFactory.create_from_db(agent._db_agent_id)
    assert {"read_file", "search_attachments", "get_mention_context"} <= set(next_turn.list_tools())
    assert {"write_file", "edit_file", "planning"}.isdisjoint(next_turn.list_tools())
    set_full_context_fixture(
        bearer_token=None,
        tenant_id=get_current_tenant(),
        user_id=canonical_test_user_id("foreign-reader"),
        agent_id=agent._db_agent_id,
    )
    denied = await dispatch(agent, conversation_id, user_id, "read_file", {"path": file_id})
    assert "ACCESS_DENIED" in denied
    assert "Evidence" not in denied


async def test_goal_run_tools_execute_without_persisted_grant_and_do_not_leak(custom_agent, monkeypatch):
    db, agent, conversation_id, user_id = custom_agent
    monkeypatch.setattr(
        "framework.goals.feature_policy.GOAL_FEATURE_TENANT_ALLOWLIST", frozenset({get_current_tenant()})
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
    context = RuntimeContext(goal_mode_active=True)
    names = prepared.resolve_selected_tool_names(None, request_context=context)
    assert "load_skill" in names
    from framework.skills.runtime import list_runtime_skills

    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
    loaded = await dispatch(
        prepared, conversation_id, user_id, "load_skill", {"skill_name": "goal-management"}, context
    )
    from framework.skills.skill import get_skill

    goal_skill = await get_skill(db, "goal-management")
    assert goal_skill is not None
    assert json.loads(loaded) == await goal_skill.load_content(db)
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
    from framework.skills.defaults import skill_id_for

    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(
            session, agent._db_agent_id, skill_ids=[skill_id_for("goal-management")]
        )
        await session.commit()
    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
    assert "update_goal_journal" in names
    assert "update_goal_journal" not in agent.list_tools()
    assert "update_goal_journal" not in prepared.resolve_selected_tool_names(None, request_context=RuntimeContext())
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
                "SELECT count(*) FROM agent_tools at JOIN tools t ON t.id = at.tool_id "
                "WHERE at.agent_id = :id AND t.name = 'update_goal_journal' "
                "AND at.is_active = true"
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
            await session.execute(text("UPDATE tools SET is_active = false WHERE name = 'update_goal_journal'"))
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
            await session.execute(text("UPDATE tools SET is_active = true WHERE name = 'update_goal_journal'"))
            await session.commit()


async def test_assigned_goal_tools_cannot_be_filtered_out_of_an_active_goal_run(custom_agent):
    from framework.services.tool_service import ToolService
    from framework.tools.catalog import GOAL_RUNTIME_TOOL_NAMES

    db, agent, _conversation_id, _user_id = custom_agent
    rows = await ToolService.list_tools_by_names(sorted(GOAL_RUNTIME_TOOL_NAMES))
    await db.replace_agent_tool_assignments(agent._db_agent_id, [row.id for row in rows])
    assigned = await AgentFactory.create_from_db(agent._db_agent_id)
    prepared = await assigned.with_runtime_tool_catalog()
    with pytest.raises(ValueError, match="excluded by selected_tools"):
        prepared.resolve_selected_tool_names([], request_context=RuntimeContext(goal_mode_active=True))


async def test_canvas_playbooks_are_derived_and_preserve_explicit_template_choices(custom_agent):
    from framework.skills.defaults import skill_id_for
    from framework.skills.runtime import list_runtime_skills

    db, agent, conversation_id, user_id = custom_agent
    canvas = skill_id_for("html-canvas")
    motion = skill_id_for("motion-html-canvas")
    template = skill_id_for("html-template-registry")
    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(session, agent._db_agent_id, skill_ids=[canvas])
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
        await db.replace_agent_assignments_in_session(session, agent._db_agent_id, skill_ids=[canvas, motion])
        await session.commit()
    assigned_agent = await AgentFactory.create_from_db(agent._db_agent_id)
    skills = await list_runtime_skills(db=db, agent_id=agent._db_agent_id)
    assert {skill.name for skill in skills} == {"html-canvas", "motion-html-canvas", "html-template-registry"}
    content = await dispatch(
        assigned_agent, conversation_id, user_id, "load_skill", {"skill_name": "html-template-registry"}
    )
    from framework.skills.skill import get_skill

    template_skill = await get_skill(db, "html-template-registry")
    assert template_skill is not None
    assert json.loads(content) == await template_skill.load_content(db)
    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(session, agent._db_agent_id, skill_ids=[motion])
        await session.commit()
    assert {skill.name for skill in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == {
        "motion-html-canvas",
        "html-template-registry",
    }
    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(session, agent._db_agent_id, skill_ids=[])
        await session.commit()
    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(session, agent._db_agent_id, skill_ids=[template])
        await session.commit()
    assert [skill.name for skill in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)] == [
        "html-template-registry"
    ]


@pytest.mark.parametrize(
    ("tool_name", "playbook", "expected"),
    [
        ("create_html_canvas", "html-canvas", {"html-canvas", "html-template-registry"}),
        ("create_motion_html_canvas", "motion-html-canvas", {"motion-html-canvas", "html-template-registry"}),
        ("create_podcast_episode", "podcast-production", {"podcast-production"}),
        ("planning", "planning", {"planning"}),
    ],
)
async def test_selected_tool_includes_loadable_playbooks_without_persisting_skill_roots(
    custom_agent, tool_name, playbook, expected
):
    from framework.services.tool_service import ToolService
    from framework.skills.defaults import skill_id_for
    from framework.skills.runtime import list_runtime_skills
    from framework.skills.skill import get_skill

    db, agent, conversation_id, user_id = custom_agent
    tool = (await ToolService.list_tools_by_names([tool_name]))[0]
    await db.replace_agent_tool_assignments(agent._db_agent_id, [tool.id])
    configured = await AgentFactory.create_from_db(agent._db_agent_id)
    assert "load_skill" in configured.list_tools()
    assert {s.name for s in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == expected
    content = await dispatch(configured, conversation_id, user_id, "load_skill", {"skill_name": playbook})
    skill = await get_skill(db, playbook)
    assert skill is not None
    assert json.loads(content) == await skill.load_content(db)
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
    await db.replace_agent_tool_assignments(agent._db_agent_id, [])
    assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
    assert "load_skill" not in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()
    # Selecting the playbook in the opposite direction supplies its tool and
    # removing an explicit tool root cannot remove the explicitly chosen skill.
    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(
            session, agent._db_agent_id, skill_ids=[skill_id_for(playbook)], tool_ids=[tool.id]
        )
        await session.commit()
    await db.replace_agent_tool_assignments(agent._db_agent_id, [])
    assert {s.name for s in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == expected
    assert tool_name in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()


async def test_workflow_skill_tools_include_their_own_playbooks(custom_agent):
    from framework.skills.runtime import list_runtime_skills

    db, agent, conversation_id, user_id = custom_agent
    skill_id = str(uuid4())
    async with db.async_session_factory() as session:
        session.add(
            SkillModel(
                id=skill_id,
                name=f"workflow-{skill_id}",
                description="Canvas workflow",
                required_tools=["create_html_canvas"],
            )
        )
        await session.commit()
    try:
        await db.assign_skill(agent._db_agent_id, skill_id)
        assert {s.name for s in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == {
            f"workflow-{skill_id}",
            "html-canvas",
            "html-template-registry",
        }
        configured = await AgentFactory.create_from_db(agent._db_agent_id)
        from framework.skills.skill import get_skill

        canvas = await get_skill(db, "html-canvas")
        assert canvas is not None
        assert json.loads(
            await dispatch(configured, conversation_id, user_id, "load_skill", {"skill_name": "html-canvas"})
        ) == await canvas.load_content(db)
        await db.unassign_skill(agent._db_agent_id, skill_id)
        assert await list_runtime_skills(db=db, agent_id=agent._db_agent_id) == []
        assert "create_html_canvas" not in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": skill_id})
            await session.commit()


async def test_playbook_requirement_changes_reconcile_tool_only_consumers(custom_agent):
    from framework.services.agent_tool_requirements import sync_agents_for_tool_skill
    from framework.services.tool_service import ToolService
    from framework.skills.runtime import list_runtime_skills
    from framework.skills.skill import get_skill

    db, agent, _conversation_id, _user_id = custom_agent
    planner = (await ToolService.list_tools_by_names(["planning"]))[0]
    await db.replace_agent_tool_assignments(agent._db_agent_id, [planner.id])
    skill = await get_skill(db, "planning")
    assert skill is not None
    original = sorted(skill.required_tools)
    try:
        await db.update_db_skill(skill.id, required_tools=[*original, "calculator", "create_html_canvas"])
        await sync_agents_for_tool_skill(db, skill.name)
        configured = await AgentFactory.create_from_db(agent._db_agent_id)
        assert "calculator" in configured.list_tools()
        assert {s.name for s in await list_runtime_skills(db=db, agent_id=agent._db_agent_id)} == {
            "planning",
            "html-canvas",
            "html-template-registry",
        }
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM agent_skills WHERE agent_id = :id"), {"id": agent._db_agent_id}
                )
                == 0
            )
    finally:
        await db.update_db_skill(skill.id, required_tools=original)
        await sync_agents_for_tool_skill(db, skill.name)
    assert "calculator" not in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()
    assert "create_html_canvas" not in (await AgentFactory.create_from_db(agent._db_agent_id)).list_tools()
