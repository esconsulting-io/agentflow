"""
Available skills block — XML catalog of skills the agent can invoke.

Reads ``skills`` JOIN ``agent_skills`` for the calling agent_id, narrowed by
the per-call ``get_skills()`` scope contextvar.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from framework.context.tool_context import get_available_tool_names, get_skills
from framework.prompts.block_registry import PromptContext, prompt_block
from framework.prompts.catalog_block import make_scope_key, render_catalog_block
from framework.skills import Skill, filter_skills_for_available_tools, list_skills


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
    scope_key=make_scope_key(get_skills, get_available_tool_names),
    configurable=True,
    cache_scope="tenant",
)
async def render(ctx: PromptContext | None = None) -> str:
    ctx = ctx or PromptContext.current(agent_name="MainAgent")

    async def _list_available_skills(*, db, agent_id, scope):
        skills = await list_skills(db=db, agent_id=agent_id, scope=scope)
        if ctx.available_tool_names is None:
            return skills
        # A catalog without its loader is not actionable: exposing skill names
        # would coach the model to call an unavailable load_skill capability.
        if "load_skill" not in ctx.available_tool_names:
            return []
        return filter_skills_for_available_tools(skills, ctx.available_tool_names)

    return await render_catalog_block(
        resource_label="skill",
        list_func=_list_available_skills,
        scope_getter=get_skills,
        render_xml=_render_xml,
    )
