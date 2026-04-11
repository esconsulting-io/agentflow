"""
Unit tests for per-agent skill targeting.
"""

from pathlib import Path

import pytest

from framework.prompts import build_prompt
from framework.prompts.block_registry import global_prompt_block_registry
from framework.prompts.builder import PromptBuilder
from framework.skills import global_skill_registry
from framework.skills.registry import Skill, SkillRegistry

pytestmark = [pytest.mark.mock_only, pytest.mark.unit]


def _build_test_skills() -> dict[str, Skill]:
    return {
        "general-skill": Skill(
            name="general-skill",
            description="Available to all agents",
            root=Path("/tmp/general-skill"),
            body="General skill body",
            agents=[],
        ),
        "emails-only-skill": Skill(
            name="emails-only-skill",
            description="Only for EmailsAgent",
            root=Path("/tmp/emails-only-skill"),
            body="Emails only skill body",
            agents=["EmailsAgent"],
        ),
        "main-only-skill": Skill(
            name="main-only-skill",
            description="Only for MainAgent",
            root=Path("/tmp/main-only-skill"),
            body="Main only skill body",
            agents=["MainAgent"],
        ),
        "salesforce-only-skill": Skill(
            name="salesforce-only-skill",
            description="Only for RecordsAgent",
            root=Path("/tmp/salesforce-only-skill"),
            body="Salesforce only skill body",
            agents=["RecordsAgent"],
        ),
        "meetings-only-skill": Skill(
            name="meetings-only-skill",
            description="Only for MeetingsAgent",
            root=Path("/tmp/meetings-only-skill"),
            body="Meetings only skill body",
            agents=["MeetingsAgent"],
        ),
    }


@pytest.fixture
def seeded_global_skills():
    """Seed global skill registry with deterministic in-memory skills."""
    original = dict(global_skill_registry._skills)
    global_skill_registry._skills = _build_test_skills()
    try:
        yield
    finally:
        global_skill_registry._skills = original


class TestSkillRegistryTargeting:
    def test_get_catalog_filters_by_agent_name(self):
        registry = SkillRegistry()
        registry._skills = _build_test_skills()

        main_catalog = [s.name for s in registry.get_catalog(agent_name="  MainAgent  ")]
        assert main_catalog == ["general-skill", "main-only-skill"]

        meetings_catalog = [s.name for s in registry.get_catalog(agent_name="MeetingsAgent")]
        assert meetings_catalog == ["general-skill", "meetings-only-skill"]

        emails_catalog = [s.name for s in registry.get_catalog(agent_name="EmailsAgent")]
        assert emails_catalog == ["emails-only-skill", "general-skill"]

        all_catalog = [s.name for s in registry.get_catalog()]
        assert all_catalog == [
            "emails-only-skill",
            "general-skill",
            "main-only-skill",
            "meetings-only-skill",
            "salesforce-only-skill",
        ]

    def test_discover_dedupes_and_normalizes_agents(self, tmp_path):
        skills_root = tmp_path / "skills"
        skill_dir = skills_root / "targeted-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            """---
name: targeted-skill
description: Targeted skill used for tests.
agents:
  - MainAgent
  - " MainAgent "
  - RecordsAgent
  - RecordsAgent
---

# Targeted Skill

Test body.
""",
            encoding="utf-8",
        )

        registry = SkillRegistry()
        registry.discover([skills_root])

        skill = registry.get_skill("targeted-skill")
        assert skill is not None
        assert skill.agents == ["MainAgent", "RecordsAgent"]


class TestPromptSkillTargeting:
    def test_build_prompt_uses_agent_name_for_skill_filtering(self, seeded_global_skills):  # noqa: ARG002
        result = build_prompt(
            blocks=["available_skills"],
            agent_name="MainAgent",
            context={"agent_name": "RecordsAgent"},  # should be overridden
            include_datetime=False,
        )

        assert "<name>general-skill</name>" in result.prompt
        assert "<name>main-only-skill</name>" in result.prompt
        assert "<name>salesforce-only-skill</name>" not in result.prompt

    def test_prompt_builder_build_uses_agent_name_for_skill_filtering(self, seeded_global_skills):  # noqa: ARG002
        builder = PromptBuilder("MainAgent")
        builder.set_enabled_blocks(["available_skills"], allow_missing_known_blocks=True)

        result = builder.build(
            additional_context={"agent_name": "RecordsAgent"}  # should be overridden
        )

        assert "<name>general-skill</name>" in result.prompt
        assert "<name>main-only-skill</name>" in result.prompt
        assert "<name>salesforce-only-skill</name>" not in result.prompt

    def test_build_prompt_includes_only_meetings_agent_skills(self, seeded_global_skills):  # noqa: ARG002
        result = build_prompt(
            blocks=["available_skills"],
            agent_name="MeetingsAgent",
            context={"agent_name": "MainAgent"},
            include_datetime=False,
        )

        assert "<name>general-skill</name>" in result.prompt
        assert "<name>meetings-only-skill</name>" in result.prompt
        assert "<name>main-only-skill</name>" not in result.prompt
        assert "<name>salesforce-only-skill</name>" not in result.prompt

    def test_build_prompt_includes_only_emails_agent_skills(self, seeded_global_skills):  # noqa: ARG002
        result = build_prompt(
            blocks=["available_skills"],
            agent_name="EmailsAgent",
            context={"agent_name": "MainAgent"},
            include_datetime=False,
        )

        assert "<name>emails-only-skill</name>" in result.prompt
        assert "<name>general-skill</name>" in result.prompt
        assert "<name>main-only-skill</name>" not in result.prompt
        assert "<name>meetings-only-skill</name>" not in result.prompt
        assert "<name>salesforce-only-skill</name>" not in result.prompt

    @pytest.mark.asyncio
    async def test_session_available_skills_block_uses_requested_agent_name(
        self,
        seeded_global_skills,  # noqa: ARG002
    ):
        blocks = await global_prompt_block_registry.build_blocks(
            "MainAgent",
            tier="session",
            names=["available_skills"],
        )

        content = blocks["available_skills"]
        assert "<name>general-skill</name>" in content
        assert "<name>main-only-skill</name>" in content
        assert "<name>salesforce-only-skill</name>" not in content
