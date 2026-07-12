"""Tests for request-scoped skill visibility in the available-skills block."""

from unittest.mock import ANY, AsyncMock

import pytest

from framework.context.tool_context import clear_context, set_available_tool_names
from framework.prompts.block_registry import PromptContext
from framework.skills import Skill
from prompts.dynamic.available_skills import PROMPT as available_skills_prompt

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _isolate_context():
    clear_context()
    yield
    clear_context()


async def test_available_skills_hides_skill_when_required_tool_is_deselected(monkeypatch: pytest.MonkeyPatch):
    podcast = Skill(
        id="podcast",
        name="podcast-production",
        description="Podcast guidance",
        body="",
        required_tools=frozenset({"create_podcast_episode"}),
    )
    general = Skill(id="general", name="general", description="General guidance", body="")
    list_skills = AsyncMock(return_value=[general, podcast])
    captured: dict[str, list[Skill]] = {}

    async def _render_catalog_block(*, list_func, **_kwargs):
        captured["skills"] = await list_func(db=object(), agent_id="agent-main", scope=None)
        return "<available_skills />"

    monkeypatch.setattr(available_skills_prompt, "list_skills", list_skills)
    monkeypatch.setattr(available_skills_prompt, "render_catalog_block", _render_catalog_block)
    set_available_tool_names({"load_skill"})

    await available_skills_prompt.render(
        PromptContext(agent_name="MainAgent", available_tool_names=frozenset({"load_skill"}))
    )

    assert [skill.name for skill in captured["skills"]] == ["general"]
    list_skills.assert_awaited_once_with(db=ANY, agent_id="agent-main", scope=None)


async def test_available_skills_is_empty_without_skill_loader(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, list[Skill]] = {}

    async def _render_catalog_block(*, list_func, **_kwargs):
        captured["skills"] = await list_func(db=object(), agent_id="agent-main", scope=None)
        return "<available_skills />"

    monkeypatch.setattr(
        available_skills_prompt,
        "list_skills",
        AsyncMock(return_value=[Skill(id="general", name="general", description="", body="")]),
    )
    monkeypatch.setattr(available_skills_prompt, "render_catalog_block", _render_catalog_block)
    set_available_tool_names({"search_web"})

    await available_skills_prompt.render(
        PromptContext(agent_name="MainAgent", available_tool_names=frozenset({"search_web"}))
    )

    assert captured["skills"] == []


async def test_available_skills_keeps_skill_when_required_tool_is_selected(monkeypatch: pytest.MonkeyPatch):
    podcast = Skill(
        id="podcast",
        name="podcast-production",
        description="Podcast guidance",
        body="",
        required_tools=frozenset({"create_podcast_episode"}),
    )
    captured: dict[str, list[Skill]] = {}

    async def _render_catalog_block(*, list_func, **_kwargs):
        captured["skills"] = await list_func(db=object(), agent_id="agent-main", scope=None)
        return "<available_skills />"

    monkeypatch.setattr(available_skills_prompt, "list_skills", AsyncMock(return_value=[podcast]))
    monkeypatch.setattr(available_skills_prompt, "render_catalog_block", _render_catalog_block)
    set_available_tool_names({"load_skill", "create_podcast_episode"})

    await available_skills_prompt.render(
        PromptContext(
            agent_name="MainAgent",
            available_tool_names=frozenset({"load_skill", "create_podcast_episode"}),
        )
    )

    assert [skill.name for skill in captured["skills"]] == ["podcast-production"]
