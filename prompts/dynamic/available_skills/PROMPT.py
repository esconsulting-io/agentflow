"""
Available skills block — XML catalog of skills the agent can invoke.

Reads ``skills`` JOIN ``agent_skills`` for the calling agent_id, narrowed by
the per-call ``get_skills()`` scope contextvar.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from framework.context.tool_context import get_skills, get_tools
from framework.prompts.block_registry import SkipPromptBlockCache, prompt_block
from framework.prompts.catalog_block import make_scope_key, make_tool_scope_key, render_catalog_block, tools_enabled
from framework.skills import Skill, filter_skills_for_available_tools, list_skills

_skills_resource_scope_key = make_scope_key(get_skills, get_tools)
# The skill catalog is only actionable through ``load_skill``.
_load_skill_scope_key = make_tool_scope_key("load_skill")


def _skills_scope_key() -> str:
    return f"{_skills_resource_scope_key()}|{_load_skill_scope_key()}"


def _render_xml(skills: Sequence[Skill]) -> str:
    lines = ["<available_skills>"]
    for skill in skills:
        lines.append("  <skill>")
        lines.append(f"    <id>{escape(skill.id)}</id>")
        lines.append(f"    <name>{escape(skill.name)}</name>")
        lines.append(f"    <description>{escape(skill.description)}</description>")
        lines.append("  </skill>")
    lines.append("</available_skills>")
    return "\n".join(lines)


@prompt_block(
    name="available_skills",
    category="capabilities",
    scope_key=_skills_scope_key,
    configurable=True,
    cache_scope="tenant",
)
async def render() -> str:
    if not tools_enabled("load_skill"):
        raise SkipPromptBlockCache("", reason="load_skill unavailable")

    async def _list_available_skills(*, db, agent_id, scope):
        skills = await list_skills(db=db, agent_id=agent_id, scope=scope)
        available_tool_names = get_tools()
        if available_tool_names is None:
            return skills
        return filter_skills_for_available_tools(skills, available_tool_names)

    return await render_catalog_block(
        resource_label="skill",
        list_func=_list_available_skills,
        scope_getter=get_skills,
        render_xml=_render_xml,
    )
