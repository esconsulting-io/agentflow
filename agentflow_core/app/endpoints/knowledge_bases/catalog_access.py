"""Shared catalog scope and read policy, resolved once per request."""

from dataclasses import dataclass

from fastapi import Request

from agentflow_core.app.endpoints.knowledge_bases.api_errors import KnowledgeBaseAccessDenied
from agentflow_core.app.endpoints.knowledge_bases.authorization import (
    knowledge_base_owner_scope_path,
    resolve_knowledge_base_scope,
)
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_principal, is_tenant_admin_user_principal
from agentflow_core.execution.scoped_runtime import runtime_resource_decisions
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.access_policy import read_policy_sql_predicate
from agentflow_core.plugins.contracts import ScopeRef

_LIST_UNAVAILABLE_DETAIL = "Tenant admin permission required to list unavailable knowledge bases."


@dataclass(frozen=True, slots=True)
class KnowledgeBaseCatalogAccess:
    sql: str
    params: dict[str, object]
    owner_scope_path: tuple[ScopeRef, ...] | None
    is_tenant_admin: bool

    @property
    def search_availability_sql(self) -> str:
        """Which KBs may be searched: available ones, and unavailable ones too for tenant admins.

        The same rule as ``get_authorized_kb_from_database`` for a read.
        """
        return "" if self.is_tenant_admin else " AND k.available = true"


def denied_managed_file_identifiers(current_user: AuthenticatedPrincipal) -> list[str]:
    """Managed-file identifiers the caller's signed runtime decisions disable, for ``:denied_files`` binds."""
    return [
        identifier
        for (kind, identifier), decision in runtime_resource_decisions(current_user).items()
        if kind == "managed_file" and decision.enabled is False
    ]


async def knowledge_base_catalog_access(
    request: Request, current_user: AuthenticatedPrincipal, *, include_unavailable: bool = False
) -> KnowledgeBaseCatalogAccess:
    """SQL predicate (alias ``k``) and binds limiting KB rows to the caller's scope, decisions and read policy.

    ``include_unavailable`` is a tenant-admin listing and drops the read policy.
    """
    if include_unavailable and not await is_tenant_admin_principal(current_user, detail=_LIST_UNAVAILABLE_DETAIL):
        raise KnowledgeBaseAccessDenied(_LIST_UNAVAILABLE_DETAIL)
    scope = await resolve_knowledge_base_scope(request, current_user)
    owner_path = await knowledge_base_owner_scope_path(request, current_user)
    is_admin = await is_tenant_admin_user_principal(
        current_user, detail="Tenant admin permission required to manage knowledge bases."
    )
    if include_unavailable:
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
        "denied_files": denied_managed_file_identifiers(current_user),
    }
    # Explicit IDs win over names; ownership and the effective catalog remain maximum boundaries.
    sql = (
        " AND NOT (k.id::text = ANY(CAST(:denied_kbs AS text[])))"
        " AND (k.id::text = ANY(CAST(:allowed_kbs AS text[]))"
        " OR NOT (k.name = ANY(CAST(:denied_kbs AS text[]))))"
    )
    if scope is not None and scope.effective_kb_ids is not None:
        params["scoped_kb_ids"] = sorted(scope.effective_kb_ids)
        sql += " AND k.id::text = ANY(CAST(:scoped_kb_ids AS text[]))"
    # Owner reach (``owner_is_readable``): tenant-wide KBs, plus KBs owned by a scope on the selected path.
    owner_clauses = ["(k.owner_provider IS NULL AND k.owner_scope_type IS NULL AND k.owner_scope_id IS NULL)"]
    for index, owner in enumerate(owner_path or ()):
        params[f"owner_provider_{index}"] = owner.provider
        params[f"owner_scope_type_{index}"] = owner.scope_type
        params[f"owner_scope_id_{index}"] = owner.scope_id
        owner_clauses.append(
            f"(k.owner_provider = :owner_provider_{index} "
            f"AND k.owner_scope_type = :owner_scope_type_{index} "
            f"AND k.owner_scope_id = :owner_scope_id_{index})"
        )
    sql += f" AND ({' OR '.join(owner_clauses)})"
    return KnowledgeBaseCatalogAccess(sql + access_sql, params, owner_path, is_admin)
