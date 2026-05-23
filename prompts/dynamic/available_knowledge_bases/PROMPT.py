"""
Available knowledge bases block — XML catalog of KBs the agent can search.

Reads ``knowledge_bases`` JOIN ``agent_knowledge_bases`` for the calling agent_id, narrowed
by the per-call ``get_knowledge_bases()`` scope contextvar.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from framework.context.tool_context import get_is_tenant_admin, get_knowledge_bases
from framework.knowledge_bases import KnowledgeBase, list_knowledge_bases
from framework.prompts.block_registry import prompt_block
from framework.prompts.catalog_block import make_scope_key, render_catalog_block

_knowledge_base_resource_scope_key = make_scope_key(get_knowledge_bases)


async def _list_readable_knowledge_bases(*, db, agent_id: str, scope: list[str] | None) -> list[KnowledgeBase]:
    return await list_knowledge_bases(
        db=db,
        agent_id=agent_id,
        scope=scope,
        enforce_read_policy=True,
    )


def _knowledge_base_scope_key() -> str:
    scope_key = _knowledge_base_resource_scope_key()
    access_key = "admin" if get_is_tenant_admin() else "user"
    return f"{access_key}:{scope_key}" if scope_key else access_key


def _render_xml(catalog: Sequence[KnowledgeBase]) -> str:
    lines = ["<available_knowledge_bases>"]
    for kb in catalog:
        lines.append("  <knowledge_base>")
        lines.append(f"    <id>{escape(kb.id)}</id>")
        lines.append(f"    <name>{escape(kb.name)}</name>")
        if kb.description:
            lines.append(f"    <description>{escape(kb.description)}</description>")
        lines.append("  </knowledge_base>")
    lines.append("</available_knowledge_bases>")
    lines.append(
        "<knowledge_base_full_doc_access>"
        "Each chunk returned by `retrieval` includes a `source` field like "
        "`kb://<kb_id>/<document_id>`. To fetch the FULL source document for a chunk "
        'that lacks context, call `read_file("kb://<kb_id>/<document_id>")`.'
        "</knowledge_base_full_doc_access>"
    )
    return "\n".join(lines)


@prompt_block(
    name="available_knowledge_bases",
    agents=[],
    category="capabilities",
    scope_key=_knowledge_base_scope_key,
    configurable=True,
)
async def render() -> str:
    return await render_catalog_block(
        resource_label="knowledge_base",
        list_func=_list_readable_knowledge_bases,
        scope_getter=get_knowledge_bases,
        render_xml=_render_xml,
    )
