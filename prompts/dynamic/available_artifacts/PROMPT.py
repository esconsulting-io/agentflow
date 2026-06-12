"""
Available artifacts block — XML catalog of artifact types the agent can emit.

Reads ``artifacts`` JOIN ``agent_artifacts`` for the calling agent_id, narrowed
by the per-call ``get_artifacts()`` scope contextvar.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from framework.artifacts import Artifact, list_artifacts
from framework.context.tool_context import get_artifacts
from framework.prompts.block_registry import prompt_block
from framework.prompts.catalog_block import make_scope_key, render_catalog_block


def _render_xml(specs: Sequence[Artifact]) -> str:
    lines = ["<available_artifacts>"]
    for spec in specs:
        teaching = spec.body.strip() if spec.body else ""
        if not teaching:
            # Cache-ref tool-result type with no teaching prompt — emit a minimal
            # entry so the LLM knows the ref-tag schema for tool results.
            teaching = (
                f'`<{spec.name} ref="CACHE_ID" />` — emit this self-closing '
                f"ref tag when a tool result includes a `cache_id` for {spec.label}."
            )
        lines.append("  <artifact>")
        lines.append(f"    <id>{escape(spec.id)}</id>")
        lines.append(f"    <name>{escape(spec.name)}</name>")
        lines.append(f"    <label>{escape(spec.label)}</label>")
        # CDATA — teaching prompts contain XML examples themselves.
        lines.append(f"    <teaching><![CDATA[{teaching}]]></teaching>")
        lines.append("  </artifact>")
    lines.append("</available_artifacts>")
    return "\n".join(lines)


@prompt_block(
    name="available_artifacts",
    agents=[],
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
