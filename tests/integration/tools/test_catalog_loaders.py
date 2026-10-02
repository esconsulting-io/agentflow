"""``load_skill`` and ``load_artifact_spec`` called by real agents on a bootstrapped tenant.

Each call is made by the agent's production turn loop (``Tool.run`` with the
runtime the executor builds, including the run's resolved tool catalog and
resource scopes), and the persisted tool response is asserted exactly against
the seeded catalog: bundled skills and artifact types synced at bootstrap.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any
import uuid

import pytest
import pytest_asyncio

from framework.context.tool_context import current_agent_id, current_tools
from framework.database.connection import get_database
from framework.skills import get_skill
from tests.integration.tools.background_children import (
    BackgroundChildren,
    ProviderCall,
    ToolUse,
    background_children,
)

pytestmark = [pytest.mark.integration]


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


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


async def test_load_skill_reads_lists_searches_and_names_each_failure(children) -> None:
    """Fails when a bound skill's body, file, listing or search drifts from the stored skill, or when a failure
    loses its specific code and next step."""
    cues = CallOnCue()
    harness: BackgroundChildren = await children(cues)
    skill = await get_skill(await get_database(), "html-canvas")
    assert skill is not None
    db = await get_database()
    design = await skill.load_content(db, file_path="design-principles.md")

    body = _text(await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas"})))
    assert body == (
        f"{skill.body}\n\n---\nAvailable files (use load_skill with file_path to read):\n  design-principles.md"
    )
    file_text = _text(
        await _call(
            harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas", "file_path": "design-principles.md"})
        )
    )
    assert file_text == design
    listing = _text(await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas", "action": "list"})))
    assert listing == "design-principles.md"
    term = "contrast"
    expected_hits = [
        f"design-principles.md:{number}: {line.strip()}"
        for number, line in enumerate(design.splitlines(), 1)
        if term in line.lower()
    ][:20]
    assert expected_hits
    hits = _text(
        await _call(
            harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas", "action": "search", "query": term})
        )
    )
    assert hits == "\n".join(expected_hits)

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
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas", "file_path": "nope.md"})),
        "SKILL_FILE_NOT_FOUND",
    )
    assert missing_file["error_message"] == (
        "File 'nope.md' not found in skill 'html-canvas'. Files: design-principles.md. Use one of these paths or "
        "action='list'; omit file_path to read the skill body."
    )
    requirements = _error(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "goal-management"})),
        "SKILL_REQUIREMENTS_UNAVAILABLE",
    )
    assert requirements["error_message"] == (
        "Skill 'goal-management' needs tools checkpoint_goal, complete_goal, which are not enabled for this run; "
        "continue without the skill."
    )
    stray_query = _error(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas", "query": "x"})),
        "VALIDATION_ERROR",
    )
    assert stray_query["error_message"] == "query is only valid when action='search'."
    no_query = _error(
        await _call(harness, cues, ToolUse("load_skill", {"skill_name": "html-canvas", "action": "search"})),
        "VALIDATION_ERROR",
    )
    assert no_query["error_message"] == (
        "query is required for action='search' and must not have leading or trailing whitespace."
    )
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

    token = current_tools.set(frozenset({"load_skill"}))
    try:
        out_of_run_scope = await harness.run_tool(
            "load_skill", {"skill_name": "html-canvas"}, harness.runtime(skills=[])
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


async def test_load_artifact_spec_returns_the_contract_and_names_each_failure(children) -> None:
    """Fails when an authored type's body drifts from the catalog row or a failure loses its specific code."""
    cues = CallOnCue()
    harness: BackgroundChildren = await children(cues)
    (report_body,) = (await harness.execute("SELECT body FROM artifacts WHERE name = 'report'")).scalars().all()
    assert report_body.strip()

    body = _text(await _call(harness, cues, ToolUse("load_artifact_spec", {"artifact_type": "report"})))
    assert body == report_body

    main_only = (
        (
            await harness.execute(
                """
                SELECT a.name FROM artifacts a JOIN agent_artifacts aa ON aa.artifact_id = a.id
                WHERE aa.agent_id = :main AND aa.is_active
                EXCEPT
                SELECT a.name FROM artifacts a JOIN agent_artifacts aa ON aa.artifact_id = a.id
                WHERE aa.agent_id = :research AND aa.is_active
                ORDER BY 1
                """,
                {"main": harness.agent_ids["MainAgent"], "research": harness.agent_ids["ResearchAgent"]},
            )
        )
        .scalars()
        .all()
    )
    authored_main_only = [name for name in main_only if name not in {"model_council", "model_election"}]
    assert authored_main_only
    unbound = authored_main_only[0]
    other_agent = _error(
        await _call(harness, cues, ToolUse("load_artifact_spec", {"artifact_type": unbound}), agent="ResearchAgent"),
        "ARTIFACT_TYPE_NOT_FOUND",
    )
    assert other_agent["error_message"].startswith(f"Artifact type '{unbound}' is not in this agent's catalog.")
    assert unbound not in other_agent["error_message"].split("catalog.")[1]
    out_of_run_scope = await harness.run_tool(
        "load_artifact_spec", {"artifact_type": "report"}, harness.runtime(artifacts=[])
    )
    assert out_of_run_scope.failed("ARTIFACT_TYPE_NOT_FOUND")["error_message"] == (
        "Artifact type 'report' is not in this agent's catalog. This agent has no authored artifact types. Use an "
        "exact <name> from <available_artifacts>."
    )

    not_found = _error(
        await _call(harness, cues, ToolUse("load_artifact_spec", {"artifact_type": "reports"})),
        "ARTIFACT_TYPE_NOT_FOUND",
    )
    assert not_found["error_message"].startswith("Artifact type 'reports' is not in this agent's catalog. Available: ")
    assert "report" in not_found["error_message"].split("Available: ")[1]
    assert "model_council" not in not_found["error_message"]
    not_authored = _error(
        await _call(harness, cues, ToolUse("load_artifact_spec", {"artifact_type": "model_council"})),
        "ARTIFACT_TYPE_NOT_AUTHORED",
    )
    assert not_authored["error_message"] == (
        "'model_council' is produced by a tool, not authored as a tag; do not load or emit it."
    )

    await harness.execute("UPDATE artifacts SET body = '' WHERE name = 'report'")
    invalid = _error(
        await _call(harness, cues, ToolUse("load_artifact_spec", {"artifact_type": "report"})),
        "ARTIFACT_SPEC_INVALID",
    )
    assert invalid["error_message"] == "Artifact type 'report' has no loadable spec; do not emit it."

    token = current_agent_id.set(None)
    try:
        no_agent = await harness.run_tool("load_artifact_spec", {"artifact_type": "report"}, _without_agent(harness))
    finally:
        current_agent_id.reset(token)
    assert no_agent.failed("MISSING_CONTEXT")["error_message"] == (
        "load_artifact_spec requires an authenticated agent execution context."
    )
    harness.assert_clean()
