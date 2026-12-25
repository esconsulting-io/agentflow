"""Apply the current runtime scope to knowledge base reads."""

from __future__ import annotations

from agentflow_core.context.tool_context import get_knowledge_base_scope
from agentflow_core.execution.scoped_runtime import has_runtime_scope_context
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.catalog_scope import (
    owner_is_readable,
    scope_refs_from_runtime_path,
)
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority


def runtime_principal_can_read_owner(principal: AuthenticatedPrincipal | None, owner_scope: ScopeRef | None) -> bool:
    """Apply the ownership ceiling for runtime callers and callers with no signed scope."""

    projection = get_knowledge_base_scope()
    if projection is not None:
        if not projection.authority.can_read_owner(owner_scope):
            return False
        if not has_runtime_scope_context(principal):
            return True
    if not has_runtime_scope_context(principal):
        return owner_is_readable(owner_scope, ())
    selected_path = scope_refs_from_runtime_path(principal.runtime_scope_path)
    return bool(selected_path) and KnowledgeBaseScopeAuthority(selected_path=selected_path).can_read_owner(owner_scope)


def runtime_principal_can_read_knowledge_base(
    principal: AuthenticatedPrincipal | None, kb_id: str, owner_scope: ScopeRef | None
) -> bool:
    """Intersect the principal's owner ceiling with a saved execution projection."""

    if not runtime_principal_can_read_owner(principal, owner_scope):
        return False
    projection = get_knowledge_base_scope()
    return projection is None or projection.allows(kb_id=kb_id, owner_scope=owner_scope, manage=False)
