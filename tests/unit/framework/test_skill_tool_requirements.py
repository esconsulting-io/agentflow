"""Tests for request-scoped skill capability filtering."""

import pytest

from framework.skills import Skill, filter_skills_for_available_tools
from framework.skills.defaults import load_skill_defaults


def test_filter_skills_keeps_unrestricted_and_satisfied_skills() -> None:
    skills = [
        Skill(id="general", name="general", description="", body=""),
        Skill(
            id="podcast",
            name="podcast-production",
            description="",
            body="",
            required_tools=frozenset({"create_podcast_episode"}),
        ),
    ]

    visible = filter_skills_for_available_tools(
        skills,
        frozenset({"load_skill", "create_podcast_episode"}),
    )

    assert [skill.name for skill in visible] == ["general", "podcast-production"]


def test_filter_skills_hides_unsatisfied_skills() -> None:
    podcast = Skill(
        id="podcast",
        name="podcast-production",
        description="",
        body="",
        required_tools=frozenset({"create_podcast_episode"}),
    )

    assert filter_skills_for_available_tools([podcast], frozenset({"load_skill"})) == []


def test_filter_skills_supports_any_of_tool_families() -> None:
    visual_templates = Skill(
        id="templates",
        name="html-template-registry",
        description="",
        body="",
        required_any_tools=frozenset({"create_html_canvas", "create_motion_html_canvas"}),
    )

    assert filter_skills_for_available_tools([visual_templates], frozenset({"create_html_canvas"})) == [
        visual_templates
    ]
    assert filter_skills_for_available_tools([visual_templates], frozenset({"load_skill"})) == []


def test_skill_rejects_overlapping_all_and_any_requirements() -> None:
    with pytest.raises(ValueError, match="same tool in both"):
        Skill(
            id="invalid",
            name="invalid",
            description="",
            body="",
            required_tools=frozenset({"search"}),
            required_any_tools=frozenset({"search"}),
        )


def test_all_tool_dependent_framework_skills_declare_capability_requirements(monkeypatch) -> None:
    monkeypatch.setenv("ATSCALE_DEMO_ENABLED", "1")
    monkeypatch.setenv("XPLOR_DEMO_ENABLED", "1")
    skills = {skill.name: skill for skill in load_skill_defaults(strict=True)}
    expected = {
        "atscale-bmw-plant-health-check",
        "customer-communications-playbook",
        "emails-agent-playbook",
        "goal-management",
        "html-canvas",
        "html-template-registry",
        "meetings-agent-playbook",
        "motion-html-canvas",
        "podcast-production",
        "records-agent-playbook",
        "research-agent-guidance",
        "snowflake-agent-playbook",
        "snowflake-tenant-data-model",
        "xplor-mariana-tek",
    }

    declared = {name for name, skill in skills.items() if skill.required_tools or skill.required_any_tools}
    assert declared == expected
