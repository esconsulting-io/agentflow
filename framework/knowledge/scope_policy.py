"""Provider-neutral knowledge-base ownership relations.

An explicit owner is the maximum visibility boundary. Bindings and ordinary
content permissions may narrow access later, but a missing owner never grants
product-wide access.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, cast

from framework.plugins.contracts import ScopeRef

KnowledgeBaseScopeRelation = Literal["unknown", "local", "inherited", "out_of_scope"]


class KnowledgeBaseOwnerError(ValueError):
    """Persisted or resolved ownership data is incomplete or inconsistent."""


def owner_scope_from_columns(
    provider: str | None,
    scope_type: str | None,
    scope_id: str | None,
) -> ScopeRef | None:
    """Build an owner reference from an all-or-none database tuple."""
    values = (provider, scope_type, scope_id)
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise KnowledgeBaseOwnerError("Knowledge-base owner scope is incomplete")
    try:
        return ScopeRef(
            provider=cast(str, provider),
            scope_type=cast(str, scope_type),
            scope_id=cast(str, scope_id),
        )
    except ValueError as exc:
        raise KnowledgeBaseOwnerError("Knowledge-base owner scope is invalid") from exc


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


def runtime_principal_can_read_owner(principal: object, owner_scope: ScopeRef | None) -> bool:
    """Apply the ownership ceiling for runtime and legacy unscoped callers."""
    from framework.execution.scoped_runtime import has_runtime_scope_context

    if not has_runtime_scope_context(principal):
        return owner_scope is None
    selected_path = scope_refs_from_runtime_path(getattr(principal, "runtime_scope_path", ()))
    return bool(selected_path) and KnowledgeBaseScopeAuthority(selected_path=selected_path).can_read_owner(owner_scope)


@dataclass(frozen=True, slots=True)
class KnowledgeBaseScopeAuthority:
    """Owner relation at one canonical provider path.

    ``inventory`` is reserved for operator tooling: it can report every row,
    including unknown owners, but it never grants lifecycle management.
    """

    selected_path: tuple[ScopeRef, ...] = ()
    inventory: bool = False
    deny_all: bool = False

    def __post_init__(self) -> None:
        if self.inventory and self.deny_all:
            raise KnowledgeBaseOwnerError("Scope authority cannot be inventory and deny-all")
        if not self.selected_path:
            return
        provider = self.selected_path[0].provider
        if any(ref.provider != provider for ref in self.selected_path):
            raise KnowledgeBaseOwnerError("Selected scope path providers must match")
        if len(set(self.selected_path)) != len(self.selected_path):
            raise KnowledgeBaseOwnerError("Selected scope path contains duplicate scopes")

    @property
    def selected_scope(self) -> ScopeRef | None:
        return self.selected_path[-1] if self.selected_path else None

    def relation(self, owner_scope: ScopeRef | None) -> KnowledgeBaseScopeRelation:
        if owner_scope is None:
            return "unknown"
        if self.deny_all or owner_scope not in self.selected_path:
            return "out_of_scope"
        return "local" if owner_scope == self.selected_scope else "inherited"

    def can_read_owner(self, owner_scope: ScopeRef | None) -> bool:
        if self.deny_all:
            return False
        if self.inventory:
            return True
        return self.relation(owner_scope) in {"local", "inherited"}

    def can_manage_owner(self, owner_scope: ScopeRef | None) -> bool:
        if self.deny_all or self.inventory or owner_scope is None:
            return False
        return owner_scope == self.selected_scope

    def owner_fields(self, owner_scope: ScopeRef | None) -> dict[str, object]:
        return {
            "owner_scope": owner_scope.model_dump() if owner_scope is not None else None,
            "scope_relation": self.relation(owner_scope),
            "can_manage": self.can_manage_owner(owner_scope),
        }


__all__ = [
    "KnowledgeBaseOwnerError",
    "KnowledgeBaseScopeAuthority",
    "KnowledgeBaseScopeRelation",
    "owner_scope_from_columns",
    "scope_refs_from_runtime_path",
    "runtime_principal_can_read_owner",
]
