"""Immutable creation scope for skills and artifact definitions.

Availability bindings can narrow access; they never transfer ownership.
Tenant-wide definitions have no owner; private child-scope definitions do.
"""

from typing import Any

from pydantic import ValidationError

from framework.knowledge.scope_policy import scope_refs_from_runtime_path
from framework.plugins.contracts import ScopeRef


def _catalog_principal(principal: Any) -> Any:
    if principal is not None:
        return principal
    # Identity initialization imports artifact JSON contracts. Execution context
    # is therefore resolved at lookup time, after that import graph is complete.
    from framework.context.tool_context import get_auth_principal

    return get_auth_principal()


def selected_catalog_scope(principal: Any = None) -> tuple[ScopeRef, ...]:
    principal = _catalog_principal(principal)
    path = scope_refs_from_runtime_path(getattr(principal, "runtime_scope_path", ()))
    if path and getattr(principal, "runtime_provider", None) != path[0].provider:
        return ()
    return path


def catalog_owner_path(selected_path: tuple[ScopeRef, ...]) -> tuple[ScopeRef, ...]:
    """The scope path that owns a definition created under ``selected_path``; empty for a tenant-wide definition.

    The directory root is the tenant catalog, so only a selection below it creates a privately owned definition,
    owned by its leaf.
    """
    return selected_path if len(selected_path) > 1 else ()


def catalog_owner_ref(owner: object) -> ScopeRef | None:
    return ScopeRef.model_validate(owner) if owner is not None else None


def can_read_catalog_owner(owner: object, principal: Any = None) -> bool:
    if owner is None:
        return True
    try:
        ref = catalog_owner_ref(owner)
    except ValidationError:
        return False
    return ref in selected_catalog_scope(principal)


def can_manage_catalog_owner(owner: object, principal: Any = None) -> bool:
    principal = _catalog_principal(principal)
    path = selected_catalog_scope(principal)
    if getattr(principal, "runtime_scope_path", ()) and not path:
        return False
    if owner is None:
        return len(path) <= 1
    try:
        return bool(path) and catalog_owner_ref(owner) == path[-1]
    except ValidationError:
        return False
