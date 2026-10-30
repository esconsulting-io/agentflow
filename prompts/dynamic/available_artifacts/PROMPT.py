"""
Available artifacts block — Level-1 XML catalog of artifact types the agent can emit.

Injects only each type's name + label + one-line ``description`` summary,
mirroring how ``available_skills`` injects name + description. The full tag
contract (required fields, attributes, examples) is the Level-2 teaching body,
loaded on demand with the ``load_artifact_spec`` tool — it is not baked into the
cached system prefix.

Reads ``artifacts`` JOIN ``agent_artifacts`` for the calling agent_id, narrowed
by the per-call ``get_artifacts()`` scope contextvar.
"""

from __future__ import annotations

from framework.artifacts.runtime import list_runtime_artifacts
from framework.context.tool_context import get_artifacts, get_skills, get_tools, is_goal_mode_active
from framework.prompts.block_registry import prompt_block
from framework.prompts.catalog_block import make_scope_key, render_catalog_block
from framework.prompts.resource_catalogs import render_artifact_catalog

_artifact_scope_key = make_scope_key(get_artifacts, get_tools)
_skill_scope_key = make_scope_key(get_skills)


def _scope_key() -> str:
    return f"{_artifact_scope_key()}|{_skill_scope_key()}|goal={is_goal_mode_active()}"


@prompt_block(
    name="available_artifacts",
    category="capabilities",
    scope_key=_scope_key,
    configurable=True,
    cache_scope="tenant",
)
async def render() -> str:
    return await render_catalog_block(
        resource_label="artifact",
        list_func=list_runtime_artifacts,
        scope_getter=get_artifacts,
        render_xml=render_artifact_catalog,
        runtime_resource_type="artifact_type",
    )
