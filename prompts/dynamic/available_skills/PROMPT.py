"""
Available skills block — XML catalog of skills the agent can invoke.

Reads ``skills`` JOIN ``agent_skills`` for the calling agent_id, narrowed by
the per-call ``get_skills()`` scope contextvar.
"""

from __future__ import annotations

from framework.context.tool_context import get_artifacts, get_skills, get_tools, is_goal_mode_active
from framework.prompts.block_registry import SkipPromptBlockCache, prompt_block
from framework.prompts.catalog_block import make_scope_key, make_tool_scope_key, render_catalog_block, tools_enabled
from framework.prompts.resource_catalogs import render_skill_catalog
from framework.skills import filter_skills_for_available_tools
from framework.skills.runtime import list_runtime_skills

_skills_resource_scope_key = make_scope_key(get_skills, get_tools)
# The skill catalog is only actionable through ``load_skill``.
_load_skill_scope_key = make_tool_scope_key("load_skill")
_artifact_scope_key = make_scope_key(get_artifacts)


def _skills_scope_key() -> str:
    return (
        f"{_skills_resource_scope_key()}|{_load_skill_scope_key()}|{_artifact_scope_key()}|goal={is_goal_mode_active()}"
    )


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
        skills = await list_runtime_skills(
            db=db, agent_id=agent_id, scope=scope, goal_mode_active=is_goal_mode_active(), tool_names=get_tools()
        )
        available_tool_names = get_tools()
        if available_tool_names is None:
            return skills
        return filter_skills_for_available_tools(skills, available_tool_names)

    return await render_catalog_block(
        resource_label="skill",
        list_func=_list_available_skills,
        scope_getter=get_skills,
        render_xml=render_skill_catalog,
        runtime_resource_type="skill",
    )
