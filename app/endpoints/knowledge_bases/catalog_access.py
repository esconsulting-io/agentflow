"""Shared catalog scope and read policy, resolved once per request."""

from dataclasses import dataclass

from fastapi import Request

from app.endpoints.knowledge_bases.helpers import (
    knowledge_base_owner_scope_path,
    prepare_knowledge_base_scope_access,
)
from app.endpoints.principal_guards import is_tenant_admin_user_principal, require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.execution.scoped_runtime import (
    runtime_effective_resources,
    runtime_resource_decisions,
    runtime_resource_type_is_governed,
)
from framework.knowledge.access_policy import read_policy_sql_predicate
from framework.knowledge.scope_policy import scope_refs_from_runtime_path
from framework.plugins.contracts import ScopeRef


@dataclass
class KnowledgeBaseCatalogAccess:
    sql: str
    params: dict[str, object]
    owner_scope_path: tuple[ScopeRef, ...] | None
    is_tenant_admin: bool


async def knowledge_base_catalog_access(
    request: Request, current_user: AuthenticatedPrincipal, *, include_unavailable: bool = False
) -> KnowledgeBaseCatalogAccess:
    selected_path = await prepare_knowledge_base_scope_access(request, current_user)
    owner_path = await knowledge_base_owner_scope_path(request, current_user)
    scoped_ids: list[str] | None = None
    if selected_path is not None:
        effective = request.state._agentflow_kb_effective_scope_config
        scoped_ids = [
            binding.resource_id
            for binding in effective.effective_resource_bindings
            if binding.resource_type == "knowledge_base"
        ]
    elif runtime_resource_type_is_governed(current_user, resource_type="knowledge_base"):
        scoped_ids = runtime_effective_resources(current_user).knowledge_bases or []
        owner_path = scope_refs_from_runtime_path(current_user.runtime_scope_path)

    is_admin = await is_tenant_admin_user_principal(
        current_user, detail="Tenant admin permission required to manage knowledge bases."
    )
    if include_unavailable:
        await require_tenant_admin_principal(
            current_user, detail="Tenant admin permission required to list unavailable knowledge bases."
        )
        access_sql, access_params = "", {}
    else:
        access_sql, access_params = read_policy_sql_predicate(
            table_alias="k", user_id=current_user.user_id, is_tenant_admin=is_admin
        )
    decisions = runtime_resource_decisions(current_user)
    params: dict[str, object] = {
        **access_params,
        "catalog_user_id": current_user.user_id,
        "denied_kbs": [
            identifier
            for (kind, identifier), decision in decisions.items()
            if kind == "knowledge_base" and decision.enabled is False
        ],
        "allowed_kbs": [
            identifier
            for (kind, identifier), decision in decisions.items()
            if kind == "knowledge_base" and decision.enabled is not False
        ],
        "denied_files": [
            identifier
            for (kind, identifier), decision in decisions.items()
            if kind == "managed_file" and decision.enabled is False
        ],
    }
    # Explicit IDs win over names; ownership and the effective catalog remain maximum boundaries.
    sql = (
        " AND NOT (k.id::text = ANY(CAST(:denied_kbs AS text[])))"
        " AND (k.id::text = ANY(CAST(:allowed_kbs AS text[]))"
        " OR NOT (k.name = ANY(CAST(:denied_kbs AS text[]))))"
    )
    if scoped_ids is not None:
        params["scoped_kb_ids"] = scoped_ids
        sql += " AND k.id::text = ANY(CAST(:scoped_kb_ids AS text[]))"
    if owner_path is None:
        sql += " AND k.owner_provider IS NULL AND k.owner_scope_type IS NULL AND k.owner_scope_id IS NULL"
    else:
        owner_clauses = []
        for index, owner in enumerate(owner_path):
            params[f"owner_provider_{index}"] = owner.provider
            params[f"owner_scope_type_{index}"] = owner.scope_type
            params[f"owner_scope_id_{index}"] = owner.scope_id
            owner_clauses.append(
                f"(k.owner_provider = :owner_provider_{index} "
                f"AND k.owner_scope_type = :owner_scope_type_{index} "
                f"AND k.owner_scope_id = :owner_scope_id_{index})"
            )
        sql += f" AND ({' OR '.join(owner_clauses) if owner_clauses else 'false'})"
    return KnowledgeBaseCatalogAccess(sql + access_sql, params, owner_path, is_admin)
