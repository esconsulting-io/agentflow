"""
Available knowledge bases block — XML catalog of KBs the agent can search.

Reads ``knowledge_bases`` JOIN ``agent_knowledge_bases`` for the calling agent_id, narrowed
by the per-call ``get_knowledge_bases()`` scope contextvar.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from framework.context.tool_context import get_is_tenant_admin, get_knowledge_bases
from framework.evals.context import active_prompt_fixture_set
from framework.evals.dispatcher import get_fixture_initial_state_value
from framework.knowledge_bases import KnowledgeBase, list_knowledge_bases
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block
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
    fixture_set = active_prompt_fixture_set() or "live"
    return f"{base}|{_doc_access_scope_key()}|fixture:{fixture_set}"


def _fixture_knowledge_bases(fixture_set: str, *, scope: list[str] | None) -> list[KnowledgeBase]:
    raw_catalog = get_fixture_initial_state_value(fixture_set, "knowledge_bases")
    if not isinstance(raw_catalog, list):
        raise ValueError(f"Fixture set {fixture_set!r} does not define a knowledge_bases catalog")
    allowed = set(scope) if scope is not None else None
    catalog: list[KnowledgeBase] = []
    for index, item in enumerate(raw_catalog):
        if not isinstance(item, dict):
            raise ValueError(f"Fixture knowledge_bases[{index}] must be an object")
        kb_id = item.get("id")
        name = item.get("name")
        description = item.get("description")
        if not isinstance(kb_id, str) or not kb_id or not isinstance(name, str) or not name:
            raise ValueError(f"Fixture knowledge_bases[{index}] must define exact id and name strings")
        if description is not None and not isinstance(description, str):
            raise ValueError(f"Fixture knowledge_bases[{index}].description must be a string or null")
        if allowed is None or kb_id in allowed:
            catalog.append(KnowledgeBase(id=kb_id, name=name, description=description))
    return catalog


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
    fixture_set = active_prompt_fixture_set()
    if fixture_set is not None:
        catalog = _fixture_knowledge_bases(fixture_set, scope=get_knowledge_bases())
        if not catalog:
            raise PromptBlockEmpty()
        return _render_xml(catalog, include_doc_access=include_doc_access)
    return await render_catalog_block(
        resource_label="knowledge_base",
        list_func=_list_readable_knowledge_bases,
        scope_getter=get_knowledge_bases,
        render_xml=lambda catalog: _render_xml(catalog, include_doc_access=include_doc_access),
    )
