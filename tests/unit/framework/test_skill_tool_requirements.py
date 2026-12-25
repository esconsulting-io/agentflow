"""Tests for request-scoped skill capability filtering."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.artifacts.catalog import Artifact
from agentflow_core.bundled.tools.internal import load_skill
from agentflow_core.context.tool_context import (
    clear_context,
    get_runtime_artifact_types,
    set_runtime_resources,
    set_tools,
)
from agentflow_core.exceptions import ToolError
from agentflow_core.resource_catalog import RuntimeResourceCatalog
from agentflow_core.skills import filter_skills_for_runtime
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.skills import build_skill


def test_filter_skills_keeps_unrestricted_and_satisfied_skills() -> None:
    skills = [
        build_skill(id="general", name="general", description="", body=""),
        build_skill(
            id="podcast",
            name="podcast-production",
            description="",
            body="",
            required_tools=frozenset({"create_podcast_episode"}),
        ),
    ]

    visible = filter_skills_for_runtime(
        skills,
        frozenset({"load_skill", "create_podcast_episode"}),
    )

    assert [skill.name for skill in visible] == ["general", "podcast-production"]


def test_filter_skills_hides_unsatisfied_skills() -> None:
    podcast = build_skill(
        id="podcast",
        name="podcast-production",
        description="",
        body="",
        required_tools=frozenset({"create_podcast_episode"}),
    )

    assert filter_skills_for_runtime([podcast], frozenset({"load_skill"})) == []


async def test_fresh_skill_requirement_cannot_expand_bound_artifact_permissions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catalog convergence during hydration must not release a body requiring a new run capability."""
    bound_skill = build_skill(
        id="f93682e3-bbe6-4abf-b183-a94868ace6df",
        name="publication-playbook",
        description="Prepare a publication.",
        body="",
        required_artifacts=frozenset({"report"}),
    )
    fresh_skill = replace(
        bound_skill,
        body="New publication instructions.",
        required_artifacts=frozenset({"report", "magazine"}),
        revision=2,
    )
    report = Artifact(
        id="c53c18be-3750-4a8b-81b9-485d0bb75393",
        name="report",
        description="Report",
        label="Report",
        icon="description",
        body="",
        default_status="Ready",
        in_progress_status="Writing",
    )
    magazine = replace(report, id="23bdd617-f1a9-44dc-b6f2-3e956c0a6c65", name="magazine")
    hydrate = AsyncMock(return_value=fresh_skill)
    files = AsyncMock(return_value={bound_skill.id: []})
    monkeypatch.setattr(load_skill, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(load_skill, "get_skill_by_id", hydrate)
    monkeypatch.setattr(load_skill, "list_skill_file_entries", files)

    clear_context()
    try:
        set_full_context_fixture(
            bearer_token=None,
            tenant_id="skill-hydration-race",
            user_id=canonical_test_user_id("skill-hydration-owner"),
            agent_id="agent-main",
        )
        set_tools({"load_skill"})
        set_runtime_resources(RuntimeResourceCatalog(skills=[bound_skill], artifacts=[report]))
        with pytest.raises(ToolError) as error:
            await load_skill.load_skill(skill_name=bound_skill.name)

        assert error.value.error_type == "SKILL_REQUIREMENTS_UNAVAILABLE"
        assert error.value.is_retryable is False
        assert error.value.message == (
            "Skill 'publication-playbook' needs artifact types magazine, which are unavailable "
            "in this run; continue without the skill."
        )
        files.assert_not_awaited()
        assert get_runtime_artifact_types() == frozenset({"report"})

        # A new run may already include the dependency through its ephemeral graph.
        set_runtime_resources(RuntimeResourceCatalog(skills=[bound_skill], artifacts=[report, magazine]))
        assert await load_skill.load_skill(skill_name=bound_skill.name) == "New publication instructions."
        assert hydrate.await_count == 2
        files.assert_awaited_once()
        assert bound_skill.required_artifacts == frozenset({"report"})
    finally:
        clear_context()
