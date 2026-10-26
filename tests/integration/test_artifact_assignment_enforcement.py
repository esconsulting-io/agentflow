"""Per-agent artifact assignment drives disclosure and enforcement end to end.

An agent learns about and emits only the artifact types assigned to it for the
current run. These tests run the real tenant catalog against PostgreSQL:

- a skill that teaches an artifact type is listed in ``<available_skills>`` and
  loadable through ``load_skill`` only while that type is assigned, and
  attaching the skill converges the type it teaches;
- the HTML template registry needs only the static canvas, so turning the
  motion canvas off leaves it listed;
- a tool that produces an artifact type is offered only while that type is
  assigned;
- the stream middleware removes an unassigned artifact tag (whole tag, cache
  ref, or unclosed at stream end) and leaves a short note instead of passing raw
  tag text to the user;
- a run without a database agent id has no artifact types at all.

Requires a migrated tenant database (``DATABASE_URL`` + ``TENANT``).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from framework.agents.agent_factory import AgentFactory
from framework.artifacts import invalidate_agent_artifact_names, resolve_runtime_artifact_types
from framework.artifacts.defaults import artifact_id_for
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.context.tool_context import set_agent_id, set_tools
from framework.database.connection import get_current_tenant, get_database
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.models.agent_models import AgentConfig
from framework.prompts.block_registry import PromptBlockEmpty, invalidate_tenant_prompt_block_cache
from framework.services.agent_resource_tool_requirements import attach_agent_resource_with_required_tools
from framework.skills.defaults import skill_id_for
from framework.streaming.artifact_middleware import UNASSIGNED_ARTIFACT_NOTE, ArtifactMiddleware
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tools.internal import load_skill as load_skill_module

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OWNER = "artifact-assignment-enforcement-test"
_REPORT_ID = artifact_id_for("report")
_HTML_CANVAS_ID = artifact_id_for("html_canvas")
_MOTION_HTML_CANVAS_ID = artifact_id_for("motion_html_canvas")


@pytest.fixture
async def tenant_db(requires_database: str):  # noqa: ARG001 - prerequisite gate
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    return db


async def _create_agent(db) -> str:
    agent_id = f"artifact-enforcement-{uuid.uuid4().hex}"
    await db.create_agent(
        AgentConfig(
            id=agent_id,
            name=f"Artifact Enforcement {uuid.uuid4().hex}",
            description="temporary integration-test agent",
            created_by_user_id=_OWNER,
            is_system_agent=False,
        )
    )
    return agent_id


async def _delete(db, *, agent_id: str, skill_id: str | None = None) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
        if skill_id is not None:
            await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": skill_id})
        await session.commit()


async def _set_artifact_assignment(db, agent_id: str, artifact_id: str, *, active: bool) -> None:
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "UPDATE agent_artifacts SET is_active = :active "
                "WHERE agent_id = :agent_id AND artifact_id = CAST(:artifact_id AS uuid)"
            ),
            {"active": active, "agent_id": agent_id, "artifact_id": artifact_id},
        )
        await session.commit()
    tenant = get_current_tenant()
    assert tenant is not None
    invalidate_agent_artifact_names(tenant)
    invalidate_tenant_prompt_block_cache(tenant)


async def _assigned_artifact_ids(db, agent_id: str) -> set[str]:
    async with db.async_session_factory() as session:
        rows = await session.execute(
            text("SELECT artifact_id::text FROM agent_artifacts WHERE agent_id = :agent_id AND is_active = true"),
            {"agent_id": agent_id},
        )
    return {row[0] for row in rows}


async def _bind_runtime(agent_id: str):
    """Bind the run state a real turn binds before prompt blocks and tools run."""
    agent = await AgentFactory.create_from_db(agent_id)
    set_agent_id(agent_id)
    allowed = await agent.bind_runtime_artifact_types(RuntimeContext())
    set_tools(agent.resolve_selected_tool_names(None))
    return agent, allowed


async def _rendered_skill_catalog() -> str:
    # Imported here: a module-level import of the top-level ``prompts`` package shadows
    # ``tests/unit/prompts`` when the whole suite is collected together.
    from prompts.dynamic.available_skills import PROMPT as available_skills_prompt

    try:
        return await available_skills_prompt.render()
    except PromptBlockEmpty:
        return ""


async def test_skill_teaching_an_unassigned_artifact_is_hidden_and_refused(tenant_db) -> None:
    db = tenant_db
    skill = await db.create_db_skill(
        name=f"report-teacher-{uuid.uuid4().hex[:12]}",
        description="Teaches the report artifact.",
        body="Emit a <report> with a title and sections.",
        required_artifacts=["report"],
        created_by_user_id=_OWNER,
    )
    skill_id = skill["id"]
    agent_id = await _create_agent(db)
    try:
        await attach_agent_resource_with_required_tools(db, agent_id, resource_type="skill", resource_id=skill_id)
        # Attaching the skill converges the artifact type it teaches.
        assert _REPORT_ID in await _assigned_artifact_ids(db, agent_id)

        await _bind_runtime(agent_id)
        assert skill["name"] in await _rendered_skill_catalog()
        assert "<report>" in await load_skill_module.load_skill(skill["name"])

        # The user turns the artifact off; the skill stays assigned but goes dormant.
        await _set_artifact_assignment(db, agent_id, _REPORT_ID, active=False)
        _agent, allowed = await _bind_runtime(agent_id)
        assert "report" not in allowed
        rendered = await _rendered_skill_catalog()
        assert skill["name"] not in rendered
        assert "<report>" not in rendered
        with pytest.raises(ToolError, match="artifacts it teaches are not assigned"):
            await load_skill_module.load_skill(skill["name"])

        # A request scope that excludes the artifact hides the skill the same way.
        await _set_artifact_assignment(db, agent_id, _REPORT_ID, active=True)
        agent = await AgentFactory.create_from_db(agent_id)
        set_agent_id(agent_id)
        await agent.bind_runtime_artifact_types(RuntimeContext(artifacts=[]))
        set_tools(agent.resolve_selected_tool_names(None))
        assert skill["name"] not in await _rendered_skill_catalog()
    finally:
        await _delete(db, agent_id=agent_id, skill_id=skill_id)


async def test_template_registry_needs_only_the_static_canvas(tenant_db) -> None:
    db = tenant_db
    agent_id = await _create_agent(db)
    try:
        await attach_agent_resource_with_required_tools(
            db, agent_id, resource_type="skill", resource_id=skill_id_for("html-template-registry")
        )
        assigned = await _assigned_artifact_ids(db, agent_id)
        assert _HTML_CANVAS_ID in assigned
        assert _MOTION_HTML_CANVAS_ID not in assigned

        _agent, _allowed = await _bind_runtime(agent_id)
        assert "html-template-registry" in await _rendered_skill_catalog()

        await _set_artifact_assignment(db, agent_id, _HTML_CANVAS_ID, active=False)
        _agent, _allowed = await _bind_runtime(agent_id)
        assert "html-template-registry" not in await _rendered_skill_catalog()
    finally:
        await _delete(db, agent_id=agent_id)


async def test_artifact_producing_tool_requires_its_artifact_assignment(tenant_db) -> None:
    db = tenant_db
    agent_id = await _create_agent(db)
    async with db.async_session_factory() as session:
        tool_id = (
            await session.execute(text("SELECT id::text FROM tools WHERE name = 'create_html_canvas'"))
        ).scalar_one()
        await db.replace_agent_assignments_in_session(
            session, agent_id, tool_ids=[tool_id], artifact_ids=[_HTML_CANVAS_ID]
        )
        await session.commit()
    try:
        agent, _allowed = await _bind_runtime(agent_id)
        assert "create_html_canvas" in agent.resolve_selected_tool_names(None)

        await _set_artifact_assignment(db, agent_id, _HTML_CANVAS_ID, active=False)
        agent, _allowed = await _bind_runtime(agent_id)
        assert "create_html_canvas" not in agent.resolve_selected_tool_names(None)
    finally:
        await _delete(db, agent_id=agent_id)


async def test_unassigned_artifact_tags_never_reach_the_user(tenant_db) -> None:
    db = tenant_db
    agent_id = await _create_agent(db)
    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(session, agent_id, artifact_ids=[_HTML_CANVAS_ID])
        await session.commit()
    try:
        _agent, allowed = await _bind_runtime(agent_id)
        assert "report" not in allowed

        def middleware() -> ArtifactMiddleware:
            return ArtifactMiddleware(f"conv_{uuid.uuid4().hex}", "msg_enforcement", allowed_artifact_types=allowed)

        note = UNASSIGNED_ARTIFACT_NOTE.format(label="report")

        complete = middleware()
        streamed = ""
        for chunk in ("Here is the summary.\n<rep", 'ort title="Q3">\n# Q3\nRevenue grew.', "\n</report>\nDone."):
            streamed += await complete.process_chunk(chunk)
        streamed += await complete.flush()
        assert streamed == f"Here is the summary.\n{note}\nDone."
        assert complete.streamed_artifact_ids == []

        cache_ref = middleware()
        streamed = await cache_ref.process_chunk('See <report ref="cr_0123456789abcdef" /> below.')
        streamed += await cache_ref.flush()
        assert streamed == f"See {note} below."

        unclosed = middleware()
        streamed = await unclosed.process_chunk("Draft:\n<report>\n# Never closed")
        streamed += await unclosed.flush()
        assert streamed == f"Draft:\n{note}"

        repeated = middleware()
        streamed = await repeated.process_chunk("<report># A</report> and <report># B</report>")
        streamed += await repeated.flush()
        assert "<report" not in streamed
        assert streamed.count(note) == 1
    finally:
        await _delete(db, agent_id=agent_id)


async def test_run_without_database_agent_id_has_no_artifact_types(tenant_db) -> None:  # noqa: ARG001
    assert await resolve_runtime_artifact_types(agent_id=None, scope=None) == frozenset()
