"""
Available skills block — XML catalog of skills the agent can invoke.

Reads ``skills`` JOIN ``agent_skills`` for the calling agent_id, narrowed by
the per-call ``get_skills()`` scope contextvar. A skill is listed only when every
tool it requires is callable and every artifact type it teaches is available to
this run.
"""

from __future__ import annotations

from framework.context.tool_context import get_runtime_artifact_types, get_skills, get_tools
from framework.prompts.block_registry import SkipPromptBlockCache, prompt_block
from framework.prompts.catalog_block import make_scope_key, make_tool_scope_key, render_catalog_block, tools_enabled
from framework.prompts.resource_catalogs import render_skill_catalog
from framework.skills import filter_skills_for_runtime, list_skills

_skills_resource_scope_key = make_scope_key(get_skills, get_tools)
_skills_artifact_scope_key = make_scope_key(get_skills, get_runtime_artifact_types)
# The skill catalog is only actionable through ``load_skill``.
_load_skill_scope_key = make_tool_scope_key("load_skill")


def _skills_scope_key() -> str:
    return f"{_skills_resource_scope_key()}|{_skills_artifact_scope_key()}|{_load_skill_scope_key()}"


@prompt_block(
    name="available_skills",
    category="capabilities",
    scope_key=_skills_scope_key,
    configurable=True,
    cache_scope="tenant",
    supports_evaluation=True,
)
async def render() -> str:
    if not tools_enabled("load_skill"):
        raise SkipPromptBlockCache("", reason="load_skill unavailable")
    available_artifact_types = get_runtime_artifact_types()
    if available_artifact_types is None:
        raise SkipPromptBlockCache("", reason="runtime artifact types unresolved")

    async def _list_available_skills(*, db, agent_id, scope):
        skills = await list_skills(db=db, agent_id=agent_id, scope=scope)
        available_tool_names = get_tools()
        if available_tool_names is None:
            return [skill for skill in skills if skill.required_artifacts <= available_artifact_types]
        return filter_skills_for_runtime(skills, available_tool_names, available_artifact_types)

    return await render_catalog_block(
        resource_label="skill",
        list_func=_list_available_skills,
        scope_getter=get_skills,
        render_xml=render_skill_catalog,
        runtime_resource_type="skill",
    )
