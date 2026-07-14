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
from framework.prompts.catalog_block import make_scope_key, make_tool_scope_key, render_catalog_block, tools_enabled

_knowledge_base_resource_scope_key = make_scope_key(get_knowledge_bases)

# The full-doc-access guidance instructs a ``retrieval`` → ``read_kb_document`` workflow;
# omit it when either tool is absent from the bound catalog so the catalog never
# advertises an uncallable path.
_DOC_ACCESS_TOOLS = ("retrieval", "read_kb_document")
_doc_access_scope_key = make_tool_scope_key(*_DOC_ACCESS_TOOLS)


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
    base = f"{access_key}:{scope_key}" if scope_key else access_key
    return f"{base}|{_doc_access_scope_key()}"


def _render_xml(catalog: Sequence[KnowledgeBase], *, include_doc_access: bool) -> str:
    lines: list[str] = []
    for kb in catalog:
        lines.append("  <knowledge_base>")
        lines.append(f"    <id>{escape(kb.id)}</id>")
        lines.append(f"    <name>{escape(kb.name)}</name>")
        if kb.description:
            lines.append(f"    <description>{escape(kb.description)}</description>")
        lines.append("  </knowledge_base>")
    if include_doc_access:
        lines.append(
            "<knowledge_base_full_doc_access>"
            "Each chunk returned by `retrieval` includes a percent-encoded `source` field like "
            "`kb://<kb_id>/<document_id>`. To fetch the FULL source document for a chunk "
            'that lacks context, call `read_kb_document("kb://<kb_id>/<document_id>")`.'
            "</knowledge_base_full_doc_access>"
        )
    return "\n".join(lines)


@prompt_block(
    name="available_knowledge_bases",
    category="capabilities",
    scope_key=_knowledge_base_scope_key,
    configurable=True,
)
async def render() -> str:
    include_doc_access = tools_enabled(*_DOC_ACCESS_TOOLS)
    return await render_catalog_block(
        resource_label="knowledge_base",
        list_func=_list_readable_knowledge_bases,
        scope_getter=get_knowledge_bases,
        render_xml=lambda catalog: _render_xml(catalog, include_doc_access=include_doc_access),
    )
