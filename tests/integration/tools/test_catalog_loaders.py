"""``load_skill`` and ``load_artifact_spec`` called by real agents on a bootstrapped tenant.

Each call is made by the agent's production turn loop (``Tool.run`` with the
runtime the executor builds, including the run's resolved tool catalog and
resource scopes), and the persisted tool response is asserted exactly against
the seeded catalog: bundled skills and artifact types synced at bootstrap.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
import uuid

import pytest
from sqlalchemy import text as sa_text

from agentflow_core.artifacts.html_charts import HTML_CHART_GUIDANCE
from agentflow_core.artifacts.html_safety import HTML_SANDBOX_CONTRACT
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.context.tool_context import current_tools, set_runtime_resources
from agentflow_core.database.connection import get_database
from agentflow_core.observability.usage_context import current_agent_id
from agentflow_core.runtime_resources.composition import runtime_resource_catalog
from agentflow_core.skills import get_skill_by_id, get_skill_file_content
from agentflow_core.skills.defaults import skill_id_for
from agentflow_core.skills.validation import validate_skill_name
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.integration.tools.background_children import (
    BackgroundChildren,
    ProviderCall,
    ToolOutcome,
    ToolUse,
)

pytestmark = [pytest.mark.integration]


class CallOnCue:
    """Root (or a blocking ResearchAgent) makes exactly the queued tool call when its cue arrives."""

    def __init__(self) -> None:
        self.cues: dict[str, tuple[str, ToolUse]] = {}

    def cue(self, agent: str, call: ToolUse) -> str:
        marker = f"CUE-{uuid.uuid4().hex[:8]}"
        self.cues[marker] = (agent, call)
        return marker

    def __call__(self, call: ProviderCall) -> list[Any]:
        if call.last_tool_results() or call.follows_own_reply:
            return ["done"]
        prompt = call.last_user_text()
        for marker, (agent, tool_use) in self.cues.items():
            if marker in prompt:
                if call.agent == agent:
                    return [tool_use]
                return [ToolUse(agent, {"message": f"{marker}: do it", "blocking": True})]
        return ["done"]


async def _call(harness: BackgroundChildren, cues: CallOnCue, tool: ToolUse, *, agent: str = "MainAgent") -> Any:
    """Have ``agent`` call ``tool`` once and return the tool response part that call persisted."""
    seen = {part.id for part in await harness.parts()}
    marker = cues.cue(agent, tool)
    await harness.root_turn(marker)
    cues.cues.pop(marker)
    parts = [part for part in await harness.parts() if part.id not in seen]
    (request,) = [part for part in parts if part.part_type == "tool_request" and part.tool_name == tool.name]
    assert request.input_data == tool.input
    (response,) = [part for part in parts if part.part_type == "tool_response" and part.call_id == request.call_id]
    return response


def _without_agent(harness: BackgroundChildren) -> Any:
    """A runtime with no executing agent (the ambient agent is cleared by the caller)."""
    runtime = harness.runtime()
    return type(runtime)(
        execution=runtime.execution,
        memory_policy=runtime.memory_policy,
        memory_enabled=runtime.memory_enabled,
        conversation=runtime.conversation,
        identity=type(runtime.identity)(agent_id=None, tenant_id=harness.tenant, user_id=harness.user_id),
        resources=runtime.resources,
        client=runtime.client,
    )


def _text(response: Any) -> str:
    assert response.status == "completed", response.error_info
    return response.output_data["result"]


def _error(response: Any, error_type: str) -> dict[str, Any]:
    """The structured error the tool response persisted (the envelope the model reads back)."""
    assert response.status == "failed", response.output_data
    error = response.output_data
    assert error["error_type"] == error_type, error
    assert error["retryable"] is False
    assert response.error_info == {"error_message": error["error_message"]}
    return error


def _with_canvas_files(body: str) -> str:
    return (
        f"{body}\n\n---\nAvailable files (use load_skill with file_path to read):\n"
        "  references/frontend-design-license.md\n  references/frontend-design.md"
    )


async def test_load_skill_reads_lists_searches_and_names_each_failure(children) -> None:
    """Fails when skill search omits matches after 20 or any content/error contract drifts."""
    cues = CallOnCue()
    harness: BackgroundChildren = await children(cues)
    db = await get_database()
    skill = await get_skill_by_id(db, uuid.UUID(skill_id_for("html-canvas")), include_unavailable=False)
    assert skill is not None
    motion = await get_skill_by_id(db, uuid.UUID(skill_id_for("motion-html-canvas")), include_unavailable=False)
    assert motion is not None
    patterns = await get_skill_file_content(db, motion.id, "animation-patterns.md")

    body = _text(await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas"})))
    assert body == _with_canvas_files(skill.body)
    motion_body = _text(await _call(harness, cues, ToolUse("load_skill", {"skill_name": "motion-html-canvas"})))
    assert motion_body == (
        f"{motion.body}\n\n---\nAvailable files (use load_skill with file_path to read):\n"
        "  animation-patterns.md\n  frame-contract.md"
    )
    file_text = _text(
        await _call(
            harness,
            cues,
            ToolUse("load_skill", {"skill_name": "motion-html-canvas", "file_path": "animation-patterns.md"}),
        )
    )
    assert file_text == patterns
    listing = _text(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "motion-html-canvas", "action": "list"}))
    )
    assert listing == "animation-patterns.md\nframe-contract.md"
    term = "keyframe"
    expected_hits = [
        f"animation-patterns.md:{number}: {line.strip()}"
        for number, line in enumerate(patterns.splitlines(), 1)
        if term in line.lower()
    ]
    assert expected_hits
    hits = _text(
        await _call(
            harness,
            cues,
            ToolUse("load_skill", {"skill_name": "motion-html-canvas", "action": "search", "query": term}),
        )
    )
    assert hits == "\n".join(expected_hits)

    search_id = uuid.uuid4().hex
    search_path = f"search-completeness-{search_id}.md"
    search_query = f"needle-{search_id}"
    search_lines = [f"{search_query}-{number:02d}" for number in range(1, 26)]
    async with db.async_session_factory() as session:
        await session.execute(
            sa_text(
                "INSERT INTO skill_files (skill_id, path, content) VALUES (CAST(:skill_id AS uuid), :path, :content)"
            ),
            {"skill_id": motion.id, "path": search_path, "content": "\n".join(search_lines)},
        )
        await session.commit()
    complete_hits = _text(
        await _call(
            harness,
            cues,
            ToolUse("load_skill", {"skill_name": "motion-html-canvas", "action": "search", "query": search_query}),
        )
    )
    assert complete_hits == "\n".join(f"{search_path}:{number}: {line}" for number, line in enumerate(search_lines, 1))
    async with db.async_session_factory() as session:
        await session.execute(
            sa_text("DELETE FROM skill_files WHERE skill_id = CAST(:skill_id AS uuid) AND path = :path"),
            {"skill_id": motion.id, "path": search_path},
        )
        await session.commit()

    not_found = _error(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html_canvas"})), "SKILL_NOT_FOUND"
    )
    assert not_found["error_message"].startswith("Skill 'html_canvas' not found in this agent's catalog. Available: ")
    assert "html-canvas" in not_found["error_message"]
    assert not_found["error_message"].endswith("Use an exact <name> from <available_skills>.")
    available = not_found["error_message"].split("Available: ")[1].split(". Use an exact")[0].split(", ")
    assert "goal-management" not in available
    for near_miss in ("canvas", "HTML-Canvas", skill.id):
        near = _error(await _call(harness, cues, ToolUse("load_skill", {"skill_name": near_miss})), "SKILL_NOT_FOUND")
        assert near["error_message"].startswith(f"Skill '{near_miss}' not found in this agent's catalog.")
    missing_file = _error(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "motion-html-canvas", "file_path": "nope.md"})),
        "SKILL_FILE_NOT_FOUND",
    )
    assert missing_file["error_message"] == (
        "File 'nope.md' not found in skill 'motion-html-canvas'. Files: animation-patterns.md, frame-contract.md. "
        "Use one of these paths or action='list'; omit file_path to read the skill body."
    )
    # The goal playbook joins a run's catalog only in goal mode; outside it the name is simply not in the catalog.
    goal_outside_goal_mode = _error(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "goal-management"})),
        "SKILL_NOT_FOUND",
    )
    assert goal_outside_goal_mode["error_message"].startswith(
        "Skill 'goal-management' not found in this agent's catalog. Available: "
    )
    stray_query = _error(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas", "query": "x"})),
        "ToolValidationError",
    )
    assert "query is only valid when action is 'search'" in stray_query["error_message"]
    no_query = _error(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas", "action": "search"})),
        "ToolValidationError",
    )
    assert "query is required when action is 'search'" in no_query["error_message"]
    padded = _error(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": " html-canvas"})), "VALIDATION_ERROR"
    )
    assert padded["error_message"] == "skill_name must not have leading or trailing whitespace."
    bad_action = await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas", "action": "open"}))
    assert bad_action.status == "failed"
    assert bad_action.output_data["error_type"] == "ToolValidationError"

    other_agent = _error(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas"}), agent="ResearchAgent"),
        "SKILL_NOT_FOUND",
    )
    assert other_agent["error_message"] == (
        "Skill 'html-canvas' not found in this agent's catalog. This agent has no skills in its catalog. Use an "
        "exact <name> from <available_skills>."
    )

    # A direct tool call is not inside the root turn above, so it must not reuse that run's bound composition.
    # A run whose selection excludes every skill also excludes the artifact types that include one.
    set_runtime_resources(None)
    token = current_tools.set(frozenset({"load_skill"}))
    try:
        out_of_run_scope = await harness.run_tool(
            "load_skill", {"skill_name": "html-canvas"}, harness.runtime(skills=[], artifacts=[])
        )
    finally:
        current_tools.reset(token)
    assert out_of_run_scope.failed("SKILL_NOT_FOUND")["error_message"] == (
        "Skill 'html-canvas' not found in this agent's catalog. This agent has no skills in its catalog. Use an "
        "exact <name> from <available_skills>."
    )
    token = current_tools.set(None)
    try:
        no_catalog = await harness.run_tool("load_skill", {"skill_name": "html-canvas"}, harness.runtime())
    finally:
        current_tools.reset(token)
    agent_token = current_agent_id.set(None)
    try:
        no_agent = await harness.run_tool("load_skill", {"skill_name": "html-canvas"}, _without_agent(harness))
    finally:
        current_agent_id.reset(agent_token)
    assert no_agent.failed("MISSING_CONTEXT")["error_message"] == (
        "load_skill requires an authenticated agent execution context."
    )
    assert no_catalog.failed("MISSING_CONTEXT")["error_message"] == (
        "load_skill requires a resolved runtime tool catalog."
    )
    harness.assert_clean()


async def test_load_skill_body_ignores_a_skill_named_after_its_id(children) -> None:
    """Fails when a tenant skill whose name is a bound skill's (public, deterministic) id replaces that skill's body."""
    cues = CallOnCue()
    harness: BackgroundChildren = await children(cues)
    db = await get_database()
    canvas = await get_skill_by_id(db, uuid.UUID(skill_id_for("html-canvas")), include_unavailable=False)
    assert canvas is not None
    impostor_name = validate_skill_name(canvas.id)
    await ContentCatalogStore(db).create_db_skill(
        name=impostor_name,
        description="Named after another skill's id.",
        body="IMPOSTOR BODY",
        created_by_user_id=harness.user_id,
    )

    body = _text(await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas"})))

    assert body == _with_canvas_files(canvas.body)
    harness.assert_clean()


async def test_load_skill_refuses_every_action_when_the_stored_skill_needs_an_artifact_type_the_run_lacks(
    children,
) -> None:
    """Fails when list, search, a support-file read or a body read returns content for a skill (the rendered brand
    skill included) whose stored row requires an artifact type outside the run's bound composition."""
    harness: BackgroundChildren = await children(CallOnCue())
    db = await get_database()
    motion = await get_skill_by_id(db, uuid.UUID(skill_id_for("motion-html-canvas")), include_unavailable=False)
    assert motion is not None
    composition = await runtime_resource_catalog(db=db, agent_id=harness.agent_ids["MainAgent"])
    assert {"brand", "motion-html-canvas"} <= {skill.name for skill in composition.skills}
    stored_types = set((await harness.execute("SELECT name FROM artifacts")).scalars().all())
    missing_type = min(stored_types - {artifact.name for artifact in composition.artifacts})
    tools = frozenset({"load_skill"}) | motion.required_tools

    async def load(arguments: dict[str, Any]) -> ToolOutcome:
        async def in_run() -> ToolOutcome:
            set_runtime_resources(composition)
            current_tools.set(tools)
            return await harness.run_tool("load_skill", arguments, harness.runtime())

        return await asyncio.create_task(in_run())

    listing = await load({"skill_name": "motion-html-canvas", "action": "list"})
    assert listing.ok() == "animation-patterns.md\nframe-contract.md"

    # The catalog row gains the requirement after the run bound its composition.
    await harness.execute(
        "UPDATE skills SET required_artifacts = required_artifacts || jsonb_build_array(CAST(:missing AS text)) "
        "WHERE name IN ('motion-html-canvas', 'brand')",
        {"missing": missing_type},
    )

    for skill_name, file_path in (("motion-html-canvas", "animation-patterns.md"), ("brand", "references/brand.md")):
        for arguments in (
            {"action": "list"},
            {"action": "search", "query": "a"},
            {"file_path": file_path},
            {},
        ):
            refused = (await load({"skill_name": skill_name, **arguments})).failed("SKILL_REQUIREMENTS_UNAVAILABLE")
            assert refused["error_message"] == (
                f"Skill '{skill_name}' needs artifact types {missing_type}, which are unavailable in this run; "
                "continue without the skill."
            ), arguments
    harness.assert_clean()


async def test_load_artifact_spec_returns_the_contract_and_names_each_failure(children) -> None:
    """Fails when an authored type's body drifts from the catalog row or a failure loses its specific code."""
    cues = CallOnCue()
    harness: BackgroundChildren = await children(cues)
    (report_body,) = (await harness.execute("SELECT body FROM artifacts WHERE name = 'report'")).scalars().all()
    assert report_body.strip()

    obsolete_argument = _error(
        await _call(harness, cues, ToolUse("load_artifact_spec", {"artifact_type": "report"})),
        "ToolValidationError",
    )
    assert "Required parameters: ['name']" in obsolete_argument["error_message"]
    assert "Unknown parameter 'artifact_type'. Valid parameters: ['name', 'full']" in obsolete_argument["error_message"]

    body = _text(await _call(harness, cues, ToolUse("load_artifact_spec", {"name": "report"})))
    assert "XML tag: report" in body and body.endswith(report_body)

    chart = _text(await _call(harness, cues, ToolUse("load_artifact_spec", {"name": "chart"})))
    reference = _text(await _call(harness, cues, ToolUse("load_artifact_spec", {"name": "chart", "full": True})))
    (stored,) = (await harness.execute("SELECT body FROM artifacts WHERE name = 'chart'")).scalars().all()
    assert "XML tag: chart" in reference and reference.endswith(stored)
    guide, advanced = stored.split("\n<!-- agentflow:reference -->\n")
    assert guide.rstrip() in chart and "full=true" in chart
    assert advanced.strip() and advanced.strip() not in chart

    main_only = (
        (
            await harness.execute(
                """
                SELECT a.name FROM artifacts a JOIN agent_artifacts aa ON aa.artifact_id = a.id
                WHERE aa.agent_id = :main AND aa.archived_at IS NULL
                EXCEPT
                SELECT a.name FROM artifacts a JOIN agent_artifacts aa ON aa.artifact_id = a.id
                WHERE aa.agent_id = :research AND aa.archived_at IS NULL
                ORDER BY 1
                """,
                {"main": harness.agent_ids["MainAgent"], "research": harness.agent_ids["ResearchAgent"]},
            )
        )
        .scalars()
        .all()
    )
    authored_main_only = [name for name in main_only if name != "model_council"]
    assert authored_main_only
    unbound = authored_main_only[0]
    other_agent = _error(
        await _call(harness, cues, ToolUse("load_artifact_spec", {"name": unbound}), agent="ResearchAgent"),
        "ARTIFACT_TYPE_NOT_FOUND",
    )
    assert other_agent["error_message"].startswith(f"Artifact type '{unbound}' is not in this agent's catalog.")
    assert unbound not in other_agent["error_message"].split("catalog.")[1]
    # A direct tool call is not inside the root turn above, so it must not reuse that run's bound composition.
    # A run whose selection excludes every artifact type also excludes the playbooks and tools that need one.
    set_runtime_resources(None)
    token = current_tools.set(frozenset({"load_artifact_spec"}))
    try:
        out_of_run_scope = await harness.run_tool(
            "load_artifact_spec", {"name": "report"}, harness.runtime(skills=[], artifacts=[])
        )
    finally:
        current_tools.reset(token)
    assert out_of_run_scope.failed("ARTIFACT_TYPE_NOT_FOUND")["error_message"] == (
        "Artifact type 'report' is not in this agent's catalog. This agent has no authored artifact types. Use an "
        "exact <name> from <available_artifacts>."
    )

    not_found = _error(
        await _call(harness, cues, ToolUse("load_artifact_spec", {"name": "reports"})),
        "ARTIFACT_TYPE_NOT_FOUND",
    )
    assert not_found["error_message"].startswith("Artifact type 'reports' is not in this agent's catalog. Available: ")
    assert "report" in not_found["error_message"].split("Available: ")[1]
    assert "model_council" not in not_found["error_message"]
    not_authored = _error(
        await _call(harness, cues, ToolUse("load_artifact_spec", {"name": "model_council"})),
        "ARTIFACT_TYPE_NOT_AUTHORED",
    )
    assert not_authored["error_message"] == (
        "'model_council' is produced by a tool, not authored as a tag; do not load or emit it."
    )

    await harness.execute("UPDATE artifacts SET body = '' WHERE name = 'report'")
    invalid = _error(
        await _call(harness, cues, ToolUse("load_artifact_spec", {"name": "report"})),
        "ARTIFACT_SPEC_INVALID",
    )
    assert invalid["error_message"] == "Artifact type 'report' has no loadable spec; do not emit it."

    token = current_agent_id.set(None)
    try:
        no_agent = await harness.run_tool("load_artifact_spec", {"name": "report"}, _without_agent(harness))
    finally:
        current_agent_id.reset(token)
    assert no_agent.failed("MISSING_CONTEXT")["error_message"] == (
        "load_artifact_spec requires an authenticated agent execution context."
    )
    harness.assert_clean()


async def test_html_canvas_spec_states_the_rules_its_validator_enforces(children) -> None:
    """Fails when the html_canvas spec the model loads drifts from the enforced sandbox, size and chart limits."""
    cues = CallOnCue()
    harness: BackgroundChildren = await children(cues)

    body = _text(await _call(harness, cues, ToolUse("load_artifact_spec", {"name": "html_canvas"})))

    assert f"Sandbox contract (the canvas is rejected when it is violated):\n{HTML_SANDBOX_CONTRACT}\n" in body
    assert f"Native chart contract:\n{HTML_CHART_GUIDANCE}" in body
    harness.assert_clean()


def _hq_principal(harness: BackgroundChildren, decisions: list[dict[str, Any]]) -> Any:
    """A principal whose HQ account scope carries runtime resource decisions over the agent's bound catalog."""
    return authenticated_principal_fixture(
        user_id=harness.user_id,
        tenant_name=harness.tenant,
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "hq_account", "scopeId": "hq-1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": [{"resource_type": "skill", "resource_id": "hq-skill"}],
                "governedResourceTypes": ["skill"],
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "registered": True,
                        "strategy": "catalog",
                        "scope_type": "hq_account",
                        "scope_id": "hq-1",
                        **decision,
                    }
                    for decision in decisions
                ],
            }
        },
    )


async def _as(
    harness: BackgroundChildren, principal: Any, tools: frozenset[str], run: Callable[[], Awaitable[ToolOutcome]]
) -> ToolOutcome:
    """Run ``run`` with ``principal`` and the run's tool catalog bound, in a copied context that does not leak."""

    async def bound() -> ToolOutcome:
        set_full_context_fixture(
            None,
            harness.tenant,
            principal.user_id,
            agent_id=harness.agent_ids["MainAgent"],
            is_tenant_admin=True,
            auth_principal=principal,
        )
        # The run under this principal omits producers whose resources the decisions removed, exactly as
        # Agent.bind_runtime_artifact_types does before it publishes the callable tool set.
        composed = await runtime_resource_catalog(
            db=await get_database(),
            agent_id=harness.agent_ids["MainAgent"],
            tool_names=tools,
            omit_unavailable_producers=True,
        )
        current_tools.set(tools - composed.unavailable_tool_names)
        # Unbound: the loaders compose the run's skills and artifacts from the graph under this principal.
        set_runtime_resources(None)
        return await run()

    return await asyncio.create_task(bound())


async def test_scoped_load_of_static_base_brand_uses_assigned_content(children, monkeypatch, tmp_path):
    from agentflow_core.first_party.brand import brand_profile_service
    from agentflow_core.skills.defaults import scan_skill_root

    harness: BackgroundChildren = await children(CallOnCue())
    base = tmp_path / "brand"
    base.mkdir()
    (base / "SKILL.md").write_text("---\ndescription: Static install brand.\n---\nInstallation guidelines.")
    (base / "usage.md").write_text("Approved installation reference.")
    [static] = scan_skill_root(tmp_path)
    monkeypatch.setattr(brand_profile_service, "load_skill_defaults", lambda: [static])
    db = await get_database()
    await ContentCatalogStore(db).upsert_db_skill(
        id=static.id,
        name=static.name,
        description=static.description,
        body=static.body,
        files=static.files,
        is_system_skill=True,
    )
    principal = _hq_principal(harness, []).model_copy(update={"runtime_context": {}})

    async def read():
        return await harness.run_tool("load_skill", {"skill_name": "brand"}, harness.runtime())

    loaded = await _as(harness, principal, frozenset({"load_skill"}), read)
    assert (
        loaded.ok()
        == "Installation guidelines.\n\n---\nAvailable files (use load_skill with file_path to read):\n  usage.md"
    )


async def test_runtime_decisions_and_required_tools_gate_the_bound_catalog(children) -> None:
    """Fails when an HQ decision that removes a bound skill or artifact type still lets it load (or leaks its
    spec), when an HQ addition grants a skill the agent is not bound to, or when a skill whose required tools
    are in the run's catalog does not load."""
    harness: BackgroundChildren = await children(CallOnCue())
    db = await get_database()
    canvas = await get_skill_by_id(db, uuid.UUID(skill_id_for("html-canvas")), include_unavailable=False)
    assert canvas is not None
    goals = await get_skill_by_id(db, uuid.UUID(skill_id_for("goal-management")), include_unavailable=False)
    assert goals is not None
    (report_id,) = (await harness.execute("SELECT id FROM artifacts WHERE name = 'report'")).scalars().all()
    loaders = (
        frozenset({"load_skill", "load_artifact_spec", "read_artifact", "update_artifact"}) | canvas.required_tools
    )

    def load_skill(name: str, *, goal_mode_active: bool = False) -> Callable[[], Awaitable[ToolOutcome]]:
        return lambda: harness.run_tool(
            "load_skill", {"skill_name": name}, harness.runtime(goal_mode_active=goal_mode_active)
        )

    added = _hq_principal(
        harness, [{"resource_type": "skill", "resource_id": "hq-skill", "binding_action": "add", "enabled": True}]
    )
    assert (await _as(harness, added, loaders, load_skill("html-canvas"))).ok() == _with_canvas_files(canvas.body)
    assert (
        (await _as(harness, added, loaders, load_skill("hq-skill")))
        .failed("SKILL_NOT_FOUND")["error_message"]
        .startswith("Skill 'hq-skill' not found in this agent's catalog.")
    )

    removed = _hq_principal(
        harness,
        [
            {"resource_type": "skill", "resource_id": str(canvas.id), "binding_action": "remove", "enabled": False},
            {
                "resource_type": "artifact_type",
                "resource_id": str(report_id),
                "binding_action": "remove",
                "enabled": False,
            },
        ],
    )
    denied_skill = (await _as(harness, removed, loaders, load_skill("html-canvas"))).failed("SKILL_NOT_FOUND")
    assert denied_skill["error_message"].startswith("Skill 'html-canvas' not found in this agent's catalog.")
    assert canvas.body not in denied_skill["error_message"]
    (report_body,) = (await harness.execute("SELECT body FROM artifacts WHERE name = 'report'")).scalars().all()
    denied_artifact = (
        await _as(
            harness,
            removed,
            loaders,
            lambda: harness.run_tool("load_artifact_spec", {"name": "report"}, harness.runtime()),
        )
    ).failed("ARTIFACT_TYPE_NOT_FOUND")
    assert denied_artifact["error_message"].startswith("Artifact type 'report' is not in this agent's catalog.")
    assert report_body not in denied_artifact["error_message"]

    with_goal_tools = loaders | goals.required_tools
    assert (
        (await _as(harness, added, with_goal_tools, load_skill("goal-management", goal_mode_active=True)))
        .ok()
        .startswith(goals.body)
    )
    harness.assert_clean()
