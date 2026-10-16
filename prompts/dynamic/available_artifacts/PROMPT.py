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

from framework.artifacts import list_artifacts
from framework.context.tool_context import get_artifacts
from framework.prompts.block_registry import prompt_block
from framework.prompts.catalog_block import make_scope_key, render_catalog_block
from framework.prompts.resource_catalogs import render_artifact_catalog


@prompt_block(
    name="available_artifacts",
    category="capabilities",
    scope_key=make_scope_key(get_artifacts),
    configurable=True,
    cache_scope="tenant",
    supports_evaluation=True,
)
async def render() -> str:
    return await render_catalog_block(
        resource_label="artifact",
        list_func=list_artifacts,
        scope_getter=get_artifacts,
        render_xml=render_artifact_catalog,
        runtime_resource_type="artifact_type",
    )
