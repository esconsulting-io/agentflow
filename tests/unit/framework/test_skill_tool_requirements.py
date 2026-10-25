"""Tests for request-scoped skill capability filtering."""

from framework.skills import Skill, filter_skills_for_runtime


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

    visible = filter_skills_for_runtime(
        skills,
        frozenset({"load_skill", "create_podcast_episode"}),
        frozenset(),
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

    assert filter_skills_for_runtime([podcast], frozenset({"load_skill"}), frozenset()) == []
