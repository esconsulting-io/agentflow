"""
Available knowledge bases block — XML catalog of KBs the agent can search.

Reads ``knowledge_bases`` JOIN ``agent_knowledge_bases`` for the calling agent_id, narrowed
by the per-call ``get_knowledge_bases()`` scope contextvar.
"""

from __future__ import annotations

from framework.context.tool_context import (
    get_auth_principal,
    get_is_tenant_admin,
    get_knowledge_base_scope,
    get_knowledge_bases,
)
from framework.evals.context import active_prompt_eval_environment
from framework.evals.dispatcher import get_eval_environment_initial_state_value
from framework.knowledge.scope_policy import runtime_principal_can_read_owner
from framework.knowledge_bases import KnowledgeBase, list_knowledge_bases
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block
from framework.prompts.catalog_block import (
    filter_runtime_resource_catalog,
    make_scope_key,
    make_tool_scope_key,
    render_catalog_block,
    tools_available,
)
from framework.prompts.resource_catalogs import render_knowledge_base_catalog


def _knowledge_base_authority_cache_value() -> object:
    projection = get_knowledge_base_scope()
    return projection.to_payload() if projection is not None else None


_knowledge_base_resource_scope_key = make_scope_key(get_knowledge_bases, _knowledge_base_authority_cache_value)

# The full-doc-access guidance instructs a ``retrieval`` → ``read_kb_document`` workflow;
# omit it when either tool is absent from the bound catalog so the catalog never
# advertises an uncallable path.
_DOC_ACCESS_TOOLS = ("retrieval", "read_kb_document")
_doc_access_scope_key = make_tool_scope_key(*_DOC_ACCESS_TOOLS)


async def _list_readable_knowledge_bases(*, db, agent_id: str, scope: list[str] | None) -> list[KnowledgeBase]:
    catalog = await list_knowledge_bases(
        db=db,
        agent_id=agent_id,
        scope=scope,
        enforce_read_policy=True,
    )
    from framework.services.knowledge_base_scope_service import runtime_visible_knowledge_base_scope

    visible_ids = set(await runtime_visible_knowledge_base_scope([kb.id for kb in catalog]))
    principal = get_auth_principal()
    return [
        kb for kb in catalog if kb.id in visible_ids and runtime_principal_can_read_owner(principal, kb.owner_scope)
    ]


def _knowledge_base_scope_key() -> str:
    scope_key = _knowledge_base_resource_scope_key()
    access_key = "admin" if get_is_tenant_admin() else "user"
    base = f"{access_key}:{scope_key}" if scope_key else access_key
    eval_environment = active_prompt_eval_environment() or "live"
    return f"{base}|{_doc_access_scope_key()}|eval-environment:{eval_environment}"


def _eval_environment_knowledge_bases(eval_environment: str, *, scope: list[str] | None) -> list[KnowledgeBase]:
    raw_catalog = get_eval_environment_initial_state_value(eval_environment, "knowledge_bases")
    if not isinstance(raw_catalog, list):
        raise ValueError(f"Eval environment {eval_environment!r} does not define a knowledge_bases catalog")
    allowed = set(scope) if scope is not None else None
    catalog: list[KnowledgeBase] = []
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
            catalog.append(KnowledgeBase(id=kb_id, name=name, description=description))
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
