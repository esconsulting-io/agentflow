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

from collections.abc import Sequence
from html import escape

from framework.artifacts import Artifact, list_artifacts
from framework.context.tool_context import get_artifacts
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block
from framework.prompts.catalog_block import make_scope_key, render_catalog_block

_CATALOG_INSTRUCTION = (
    "These are the artifact types you can emit; each entry is a one-line summary. "
    "When an entry tells you to load the spec, you MUST call "
    'load_artifact_spec(artifact_type="<name>") before emitting that type for the first time '
    "in a conversation: these are authored-XML types (drafts, report, tables, canvases, magazine) "
    "whose exact tag contract you cannot guess, and a malformed tag is rejected. "
    "Types you surface with a self-closing ref tag after a tool returns a cache_id, and tool-driven "
    "types, need no spec load — their summary plus your cached-results instructions already cover them; "
    "still call load_artifact_spec if you are genuinely unsure of a tag's schema."
)
# These remain normal registered artifacts for tool outputs/spec loading; they
# are hidden only from the LLM-authored artifact catalog because the model
# should not emit them directly.
_HIDDEN_LLM_CATALOG_ARTIFACTS = frozenset(
    {
        "model_council",
        "model_election",
        "python_execution_result",
    }
)


def _render_xml(specs: Sequence[Artifact]) -> str:
    visible_specs = [spec for spec in specs if spec.name not in _HIDDEN_LLM_CATALOG_ARTIFACTS]
    if not visible_specs:
        raise PromptBlockEmpty()
    lines = ["<available_artifacts>", f"  <instructions>{escape(_CATALOG_INSTRUCTION)}</instructions>"]
    for spec in visible_specs:
        # No type <id>: the model loads specs and emits tags by name, so the
        # per-type UUID would be pure token noise it never references.
        lines.append("  <artifact>")
        lines.append(f"    <name>{escape(spec.name)}</name>")
        lines.append(f"    <label>{escape(spec.label)}</label>")
        lines.append(f"    <description>{escape(spec.description)}</description>")
        lines.append("  </artifact>")
    lines.append("</available_artifacts>")
    return "\n".join(lines)


@prompt_block(
    name="available_artifacts",
    category="capabilities",
    scope_key=make_scope_key(get_artifacts),
    configurable=True,
    cache_scope="tenant",
)
async def render() -> str:
    return await render_catalog_block(
        resource_label="artifact",
        list_func=list_artifacts,
        scope_getter=get_artifacts,
        render_xml=_render_xml,
    )
