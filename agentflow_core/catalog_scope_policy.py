"""Resolve catalog ownership against the authenticated request principal."""

from collections.abc import Callable

from pydantic import ValidationError

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.catalog_scope import (
    catalog_owner_path,
    owner_is_manageable,
    owner_is_readable,
    scope_refs_from_runtime_path,
)
from agentflow_core.plugins.contracts import ScopeRef


def _catalog_principal(principal: AuthenticatedPrincipal | None) -> AuthenticatedPrincipal | None:
    if principal is not None:
        return principal
    return get_auth_principal()


def selected_catalog_scope(principal: AuthenticatedPrincipal | None = None) -> tuple[ScopeRef, ...]:
    principal = _catalog_principal(principal)
    if principal is None:
        return ()
    path = scope_refs_from_runtime_path(principal.runtime_scope_path)
    if path and principal.runtime_provider != path[0].provider:
        return ()
    return path


def catalog_creation_owner(principal: AuthenticatedPrincipal | None = None) -> dict[str, str] | None:
    """The stored ``owner_scope`` of a definition ``principal`` creates; a carried but invalid scope path is refused."""
    principal = _catalog_principal(principal)
    path = selected_catalog_scope(principal)
    if principal is not None and principal.runtime_scope_path and not path:
        raise ValueError("Creation requires a valid verified scope path")
    owner_path = catalog_owner_path(path)
    return owner_path[-1].model_dump() if owner_path else None


def catalog_owner_ref(owner: object) -> ScopeRef | None:
    return ScopeRef.model_validate(owner) if owner is not None else None


def catalog_owner_reader(principal: AuthenticatedPrincipal | None = None) -> Callable[[object], bool]:
    """The read check for many owners, with the caller's scope resolved once, now.

    Use the returned check for one selection and drop it: it keeps answering for this caller after the context's
    principal changes.
    """
    path = selected_catalog_scope(principal)

    def can_read(owner: object) -> bool:
        try:
            ref = catalog_owner_ref(owner)
        except ValidationError:
            return False
        return owner_is_readable(ref, path)

    return can_read


def can_read_catalog_owner(owner: object, principal: AuthenticatedPrincipal | None = None) -> bool:
    return catalog_owner_reader(principal)(owner)


def can_manage_catalog_owner(owner: object, principal: AuthenticatedPrincipal | None = None) -> bool:
    principal = _catalog_principal(principal)
    path = selected_catalog_scope(principal)
    if principal is not None and principal.runtime_scope_path and not path:
        return False
    try:
        return owner_is_manageable(catalog_owner_ref(owner), path)
    except ValidationError:
        return False
