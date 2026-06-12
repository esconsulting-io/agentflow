"""
Available skills block — XML catalog of skills the agent can invoke.

Reads ``skills`` JOIN ``agent_skills`` for the calling agent_id, narrowed by
the per-call ``get_skills()`` scope contextvar.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from framework.context.tool_context import get_skills
from framework.prompts.block_registry import prompt_block
from framework.prompts.catalog_block import make_scope_key, render_catalog_block
from framework.skills import Skill, list_skills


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
    agents=[],
    category="capabilities",
    scope_key=make_scope_key(get_skills),
    configurable=True,
    cache_scope="tenant",
)
async def render() -> str:
    return await render_catalog_block(
        resource_label="skill",
        list_func=list_skills,
        scope_getter=get_skills,
        render_xml=_render_xml,
    )
