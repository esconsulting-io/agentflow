"""Owner scope for skills, artifact types, prompt blocks and knowledge bases.

An ownerless definition is tenant-wide: every caller reads it, and a caller with no selected scope or with the
directory root selected manages it. An owned definition belongs to one scope below the root: a caller whose selected
path contains that scope reads it, and only a caller with exactly that scope selected manages it. A definition created
with no selection or at the root is ownerless; one created below the root is owned by the selected leaf.

Availability bindings can narrow access; they never transfer ownership.
"""

from collections.abc import Mapping, Sequence
from typing import cast

from pydantic import ValidationError

from framework.identity.principal import AuthenticatedPrincipal
from framework.plugins.contracts import ScopeRef


def scope_refs_from_runtime_path(path: object) -> tuple[ScopeRef, ...]:
    """Parse a signed runtime path; invalid or mixed-provider paths deny all."""
    if not isinstance(path, Sequence) or isinstance(path, (str, bytes)):
        return ()
    refs: list[ScopeRef] = []
    allowed_keys = {"provider", "scopeType", "scopeId", "displayName", "description", "parent", "metadata"}
    for raw in path:
        if not isinstance(raw, Mapping):
            return ()
        if set(raw) - allowed_keys:
            return ()
        values = (raw.get("provider"), raw.get("scopeType"), raw.get("scopeId"))
        if any(not isinstance(value, str) or not value or value != value.strip() for value in values):
            return ()
        provider, scope_type, scope_id = (cast(str, value) for value in values)
        try:
            refs.append(ScopeRef(provider=provider, scope_type=scope_type, scope_id=scope_id))
        except ValueError:
            return ()
    if not refs or len(set(refs)) != len(refs):
        return ()
    if any(ref.provider != refs[0].provider for ref in refs):
        return ()
    return tuple(refs)


def owner_is_readable(owner: ScopeRef | None, selected_path: tuple[ScopeRef, ...]) -> bool:
    """Whether a caller at ``selected_path`` (empty: no selection) reads a definition owned by ``owner``."""
    return owner is None or owner in selected_path


def owner_is_manageable(owner: ScopeRef | None, selected_path: tuple[ScopeRef, ...]) -> bool:
    """Whether a caller at ``selected_path`` (empty: no selection) manages a definition owned by ``owner``."""
    if owner is None:
        return len(selected_path) <= 1
    return bool(selected_path) and owner == selected_path[-1]


def catalog_owner_path(selected_path: tuple[ScopeRef, ...]) -> tuple[ScopeRef, ...]:
    """The scope path that owns a definition created under ``selected_path``; empty for a tenant-wide definition.

    The directory root is the tenant catalog, so only a selection below it creates a privately owned definition,
    owned by its leaf.
    """
    return selected_path if len(selected_path) > 1 else ()


def _catalog_principal(principal: AuthenticatedPrincipal | None) -> AuthenticatedPrincipal | None:
    if principal is not None:
        return principal
    # Identity initialization imports artifact JSON contracts. Execution context
    # is therefore resolved at lookup time, after that import graph is complete.
    from framework.context.tool_context import get_auth_principal  # noqa: PLC0415  # LAYER-1: cycle with tool_context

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


def can_read_catalog_owner(owner: object, principal: AuthenticatedPrincipal | None = None) -> bool:
    try:
        ref = catalog_owner_ref(owner)
    except ValidationError:
        return False
    return owner_is_readable(ref, selected_catalog_scope(principal))


def can_manage_catalog_owner(owner: object, principal: AuthenticatedPrincipal | None = None) -> bool:
    principal = _catalog_principal(principal)
    path = selected_catalog_scope(principal)
    if principal is not None and principal.runtime_scope_path and not path:
        return False
    try:
        return owner_is_manageable(catalog_owner_ref(owner), path)
    except ValidationError:
        return False
