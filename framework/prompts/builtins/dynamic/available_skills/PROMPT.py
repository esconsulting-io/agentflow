"""
Available skills block — XML catalog of skills the agent can invoke.

Lists the run's resource-graph composition: the agent's independently selected
skills plus the skills its tools, artifacts and active goal include, narrowed
by the per-call ``get_skills()`` scope and the caller's runtime policy (both applied
by ``list_runtime_skills``). A skill is listed only when every tool it requires is
callable in this run.
"""

from __future__ import annotations

from framework.context.tool_context import (
    get_artifacts,
    get_runtime_resources,
    get_skills,
    get_tools,
    is_goal_mode_active,
)
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block
from framework.prompts.catalog_block import make_scope_key, make_tool_scope_key, render_catalog_block, tools_available
from framework.prompts.resource_catalogs import render_skill_catalog
from framework.skills import filter_skills_for_runtime
from framework.skills.runtime import list_runtime_skills

_skills_resource_scope_key = make_scope_key(get_skills, get_tools)
_artifact_scope_key = make_scope_key(get_artifacts)
# The skill catalog is only actionable through ``load_skill``.
_load_skill_scope_key = make_tool_scope_key("load_skill")


def _bound_skill_names() -> str:
    resources = get_runtime_resources()
    if resources is None:
        return "unbound"
    names = ",".join(sorted(skill.name for skill in resources.skills))
    return names if resources.skill_preview is None else f"{names}|preview={resources.skill_preview.content_sha256}"


def _skills_scope_key() -> str:
    return (
        f"{_skills_resource_scope_key()}|{_artifact_scope_key()}|{_load_skill_scope_key()}"
        f"|goal={is_goal_mode_active()}|bound={_bound_skill_names()}"
    )


@prompt_block(
    name="available_skills",
    category="capabilities",
    scope_key=_skills_scope_key,
    configurable=True,
    cache_scope="tenant",
    supports_evaluation=True,
)
async def render() -> str:
    if not tools_available("load_skill"):
        raise PromptBlockEmpty()

    async def _list_available_skills(*, db, agent_id, scope):
        available_tool_names = get_tools()
        skills = await list_runtime_skills(
            db=db,
            agent_id=agent_id,
            scope=scope,
            goal_mode_active=is_goal_mode_active(),
            tool_names=available_tool_names,
        )
        if available_tool_names is None:
            return skills
        return filter_skills_for_runtime(skills, available_tool_names)

    return await render_catalog_block(
        resource_label="skill",
        list_func=_list_available_skills,
        scope_getter=get_skills,
        render_xml=render_skill_catalog,
    )
