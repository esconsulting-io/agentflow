"""
Available knowledge bases block — XML catalog of KBs the agent can search.

Reads ``knowledge_bases`` JOIN ``agent_knowledge_bases`` for the calling agent_id, narrowed
by the per-call ``get_knowledge_bases()`` scope contextvar.
"""

from __future__ import annotations

from agentflow_core.context.tool_context import (
    get_is_tenant_admin,
    get_knowledge_base_scope,
    get_knowledge_bases,
)
from agentflow_core.evals.context import active_prompt_eval_environment
from agentflow_core.evals.dispatcher import get_eval_environment_initial_state_value
from agentflow_core.execution.scoped_runtime import filter_runtime_resource_catalog
from agentflow_core.knowledge import run_access
from agentflow_core.knowledge.catalog import KnowledgeBaseCatalogEntry
from agentflow_core.plugins.knowledge_scope import owner_scope_from_columns
from agentflow_core.prompts.block_registry import prompt_block
from agentflow_core.prompts.catalog_block import (
    make_scope_key,
    make_tool_scope_key,
    render_catalog_block,
    tools_available,
)
from agentflow_core.prompts.errors import PromptBlockEmpty
from agentflow_core.prompts.resource_catalogs import render_knowledge_base_catalog


def _knowledge_base_authority_cache_value() -> object:
    projection = get_knowledge_base_scope()
    return projection.to_payload() if projection is not None else None


_knowledge_base_resource_scope_key = make_scope_key(get_knowledge_bases, _knowledge_base_authority_cache_value)

# The full-doc-access guidance instructs a ``retrieval`` → ``read_kb_document`` workflow;
# omit it when either tool is absent from the bound catalog so the catalog never
# advertises an uncallable path.
_DOC_ACCESS_TOOLS = ("retrieval", "read_kb_document")
_doc_access_scope_key = make_tool_scope_key(*_DOC_ACCESS_TOOLS)


async def _list_readable_knowledge_bases(
    *,
    db,  # noqa: ARG001 - catalog callback supplies it; the authority reader owns its tenant-scoped session.
    agent_id: str,
    scope: list[str] | None,
) -> list[KnowledgeBaseCatalogEntry]:

    records = await run_access.readable_run_knowledge_bases(scope, agent_id=agent_id)
    return sorted(
        (
            KnowledgeBaseCatalogEntry(
                id=str(record.id),
                name=record.name,
                description=record.description,
                available=record.available,
                owner_scope=owner_scope_from_columns(
                    record.owner_provider, record.owner_scope_type, record.owner_scope_id
                ),
            )
            for record in records
        ),
        key=lambda kb: kb.name,
    )


def _knowledge_base_scope_key() -> str:
    scope_key = _knowledge_base_resource_scope_key()
    access_key = "admin" if get_is_tenant_admin() else "user"
    base = f"{access_key}:{scope_key}" if scope_key else access_key
    eval_environment = active_prompt_eval_environment() or "live"
    return f"{base}|{_doc_access_scope_key()}|eval-environment:{eval_environment}"


def _eval_environment_knowledge_bases(
    eval_environment: str, *, scope: list[str] | None
) -> list[KnowledgeBaseCatalogEntry]:
    raw_catalog = get_eval_environment_initial_state_value(eval_environment, "knowledge_bases")
    if not isinstance(raw_catalog, list):
        raise ValueError(f"Eval environment {eval_environment!r} does not define a knowledge_bases catalog")
    allowed = set(scope) if scope is not None else None
    catalog: list[KnowledgeBaseCatalogEntry] = []
    for index, item in enumerate(raw_catalog):
        if not isinstance(item, dict):
            raise ValueError(f"Eval environment knowledge_bases[{index}] must be an object")
        kb_id = item.get("id")
        name = item.get("name")
        description = item.get("description")
        if not isinstance(kb_id, str) or not kb_id or not isinstance(name, str) or not name:
            raise ValueError(f"Eval environment knowledge_bases[{index}] must define exact id and name strings")
        if description is not None and not isinstance(description, str):
            raise ValueError(f"Eval environment knowledge_bases[{index}].description must be a string or null")
        if allowed is None or kb_id in allowed:
            catalog.append(KnowledgeBaseCatalogEntry(id=kb_id, name=name, description=description))
    return catalog


@prompt_block(
    name="available_knowledge_bases",
    category="capabilities",
    scope_key=_knowledge_base_scope_key,
    configurable=True,
    supports_evaluation=True,
)
async def render() -> str:
    include_doc_access = tools_available(*_DOC_ACCESS_TOOLS)
    eval_environment = active_prompt_eval_environment()
    if eval_environment is not None:
        catalog = _eval_environment_knowledge_bases(eval_environment, scope=get_knowledge_bases())
        catalog = filter_runtime_resource_catalog(catalog, resource_type="knowledge_base")
        if not catalog:
            raise PromptBlockEmpty()
        return render_knowledge_base_catalog(catalog, include_doc_access=include_doc_access)
    return await render_catalog_block(
        resource_label="knowledge_base",
        list_func=_list_readable_knowledge_bases,
        scope_getter=get_knowledge_bases,
        render_xml=lambda catalog: render_knowledge_base_catalog(catalog, include_doc_access=include_doc_access),
        runtime_resource_type="knowledge_base",
    )
