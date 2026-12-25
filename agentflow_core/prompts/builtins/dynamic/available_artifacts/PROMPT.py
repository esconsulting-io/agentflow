"""
Available artifacts block — Level-1 XML catalog of artifact types the agent can emit.

Injects only each type's name + label + one-line ``description`` summary,
mirroring how ``available_skills`` injects name + description. The full tag
contract (required fields, attributes, examples) is the Level-2 teaching body,
loaded on demand with the ``load_artifact_spec`` tool — it is not baked into the
cached system prefix.

Lists the run's resource-graph composition: the agent's independently selected
artifact types plus the outputs its tools and skills include, narrowed by the
per-call ``get_artifacts()`` scope contextvar.
"""

from __future__ import annotations

from agentflow_core.context.tool_context import (
    get_artifacts,
    get_runtime_artifact_types,
    get_skills,
    get_tools,
    is_goal_mode_active,
)
from agentflow_core.prompts.block_registry import prompt_block
from agentflow_core.prompts.catalog_block import make_scope_key, render_catalog_block
from agentflow_core.prompts.resource_catalogs import render_artifact_catalog
from agentflow_core.runtime_resources.artifacts import list_runtime_artifacts

_artifact_scope_key = make_scope_key(get_artifacts, get_tools)
_skill_scope_key = make_scope_key(get_skills)


def _scope_key() -> str:
    bound = get_runtime_artifact_types()
    bound_key = "unbound" if bound is None else ",".join(sorted(bound))
    return f"{_artifact_scope_key()}|{_skill_scope_key()}|goal={is_goal_mode_active()}|bound={bound_key}"


@prompt_block(
    name="available_artifacts",
    category="capabilities",
    scope_key=_scope_key,
    configurable=True,
    cache_scope="tenant",
    supports_evaluation=True,
)
async def render() -> str:
    return await render_catalog_block(
        resource_label="artifact",
        list_func=list_runtime_artifacts,
        scope_getter=get_artifacts,
        render_xml=render_artifact_catalog,
        runtime_resource_type="artifact_type",
    )
