"""The resource dependency graph drives artifact disclosure and enforcement end to end.

An agent learns about and emits only the artifact types its run composes. These
tests run the real tenant catalog against PostgreSQL:

- a skill includes the artifact type it teaches without persisting it, and an
  explicit run scope that excludes that type fails before the run;
- the HTML template registry includes only the static canvas;
- a tool that produces an artifact type includes that type and its playbook;
- the stream middleware removes an artifact tag the run does not compose (whole
  tag, cache ref, or unclosed at stream end) and leaves a short note instead of
  passing raw tag text to the user.

Requires a migrated tenant database (``DATABASE_URL`` + ``TENANT``).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from framework.agents.agent_factory import AgentFactory
from framework.artifacts.defaults import artifact_id_for
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore, attach_agent_resource_with_required_tools
from framework.catalog_authoring.content_catalog_store import ContentCatalogStore
from framework.context.tool_context import get_runtime_resources, set_tools
from framework.database.connection import get_database
from framework.execution.runtime_context import RuntimeContext
from framework.models.agent_models import AgentConfig
from framework.observability.usage_context import set_agent_id
from framework.prompts.errors import PromptBlockEmpty
from framework.skills.defaults import skill_id_for
from framework.streaming.artifact_buffer import UNASSIGNED_ARTIFACT_NOTE
from framework.streaming.artifact_middleware import ArtifactMiddleware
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
    await AgentCatalogStore(db).create_agent(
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


async def _assigned_artifact_ids(db, agent_id: str) -> set[str]:
    async with db.async_session_factory() as session:
        rows = await session.execute(
            text("SELECT artifact_id::text FROM agent_artifacts WHERE agent_id = :agent_id AND archived_at IS NULL"),
            {"agent_id": agent_id},
        )
    return {row[0] for row in rows}


async def _bind_runtime(agent_id: str):
    """Bind the run state a real turn binds before prompt blocks and tools run."""
    agent = await AgentFactory.create_from_db(agent_id)
    set_agent_id(agent_id)
    allowed = await agent.bind_runtime_artifact_types(RuntimeContext(memory_enabled=True))
    set_tools(agent.resolve_selected_tool_names(None))
    return agent, allowed


async def _rendered_skill_catalog() -> str:
    # Imported here: a module-level import of the top-level ``prompts`` package shadows
    # ``tests/unit/prompts`` when the whole suite is collected together.
    from framework.prompts.builtins.dynamic.available_skills import PROMPT as available_skills_prompt

    try:
        return await available_skills_prompt.render()
    except PromptBlockEmpty:
        return ""


async def test_skill_includes_the_artifact_it_teaches_without_persisting_it(tenant_db) -> None:
    db = tenant_db
    skill = await ContentCatalogStore(db).create_db_skill(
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
        # Derived outputs are composed per run, never persisted as assignments.
        assert _REPORT_ID not in await _assigned_artifact_ids(db, agent_id)

        _agent, allowed = await _bind_runtime(agent_id)
        assert "report" in allowed
        assert skill["name"] in await _rendered_skill_catalog()
        assert "<report>" in await load_skill_module.load_skill(skill["name"])

        # An explicit run scope that excludes the taught type is incomplete and fails before the run.
        agent = await AgentFactory.create_from_db(agent_id)
        set_agent_id(agent_id)
        with pytest.raises(ValueError, match="scope excludes"):
            await agent.bind_runtime_artifact_types(RuntimeContext(memory_enabled=True, artifacts=[]))
    finally:
        await _delete(db, agent_id=agent_id, skill_id=skill_id)


async def test_template_registry_includes_only_the_static_canvas(tenant_db) -> None:
    db = tenant_db
    agent_id = await _create_agent(db)
    try:
        await attach_agent_resource_with_required_tools(
            db, agent_id, resource_type="skill", resource_id=skill_id_for("html-template-registry")
        )
        assert await _assigned_artifact_ids(db, agent_id) == set()

        _agent, allowed = await _bind_runtime(agent_id)
        assert "html_canvas" in allowed
        assert "motion_html_canvas" not in allowed
        assert "html-template-registry" in await _rendered_skill_catalog()
    finally:
        await _delete(db, agent_id=agent_id)


async def test_artifact_producing_tool_includes_its_output_and_playbook(tenant_db) -> None:
    db = tenant_db
    agent_id = await _create_agent(db)
    async with db.async_session_factory() as session:
        tool_id = (await session.execute(text("SELECT id::text FROM tools WHERE name = 'planning'"))).scalar_one()
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, agent_id, tool_ids=[tool_id])
        await session.commit()
    try:
        agent, _allowed = await _bind_runtime(agent_id)
        assert "planning" in agent.resolve_selected_tool_names(None)
        resources = get_runtime_resources()
        assert resources is not None and "draft_plan" in {artifact.name for artifact in resources.artifacts}
        assert "planning" in await _rendered_skill_catalog()
        assert await _assigned_artifact_ids(db, agent_id) == set()
    finally:
        await _delete(db, agent_id=agent_id)


async def test_unassigned_artifact_tags_never_reach_the_user(tenant_db) -> None:
    db = tenant_db
    agent_id = await _create_agent(db)
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent_id, artifact_ids=[_HTML_CANVAS_ID]
        )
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
