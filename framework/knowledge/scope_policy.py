"""Knowledge-base owner relations and the execution-carried read ceiling.

Owner reach follows the shared rule in ``framework.services.catalog_scope_policy``: an ownerless KB is tenant-wide
and an owned KB is reachable from its owner scope and the scopes below it. Bindings and content permissions narrow
access further.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

from sqlalchemy.ext.asyncio import AsyncSession

from framework.identity.principal import AuthenticatedPrincipal
from framework.plugins.contracts import ScopeRef, ScopeWriteRequest
from framework.services.catalog_scope_policy import (
    owner_is_manageable,
    owner_is_readable,
    scope_refs_from_runtime_path,
)
from framework.services.scope_lifecycle import validate_scope_writes_in_session

KnowledgeBaseScopeRelation = Literal["tenant", "local", "inherited", "out_of_scope"]
KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY = "knowledge_base_scope"


class KnowledgeBaseOwnerError(ValueError):
    """Persisted or resolved ownership data is incomplete or inconsistent."""


async def validate_knowledge_base_owner_in_session(session: AsyncSession, owner_scope: ScopeRef | None) -> None:
    """Guard an owned write without confusing provider rejection with ingestion errors."""
    if owner_scope is not None:
        try:
            await validate_scope_writes_in_session(session, (ScopeWriteRequest(scope=owner_scope),))
        except ValueError:
            raise KnowledgeBaseOwnerError("Scope is unavailable") from None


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


def runtime_principal_can_read_owner(principal: AuthenticatedPrincipal | None, owner_scope: ScopeRef | None) -> bool:
    """Apply the ownership ceiling for runtime callers and callers with no signed scope."""
    from framework.context.tool_context import (  # noqa: PLC0415  # LAYER-1: context.tool_context imports framework.knowledge back (cycle)
        get_knowledge_base_scope,
    )
    from framework.execution.scoped_runtime import (  # noqa: PLC0415  # LAYER-1: execution.scoped_runtime imports framework.knowledge back (cycle)
        has_runtime_scope_context,
    )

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
    from framework.context.tool_context import (  # noqa: PLC0415  # LAYER-1: context.tool_context imports framework.knowledge back (cycle)
        get_knowledge_base_scope,
    )

    if not runtime_principal_can_read_owner(principal, owner_scope):
        return False
    projection = get_knowledge_base_scope()
    return projection is None or projection.allows(kb_id=kb_id, owner_scope=owner_scope, manage=False)


@dataclass(frozen=True, slots=True)
class KnowledgeBaseScopeAuthority:
    """Owner relation at one canonical provider path.

    An empty ``selected_path`` is a caller with no selected scope. ``inventory`` is reserved for operator tooling: it
    reads every row but never grants lifecycle management.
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
        if self.deny_all or not owner_is_readable(owner_scope, self.selected_path):
            return "out_of_scope"
        if owner_scope is None:
            return "tenant"
        return "local" if owner_scope == self.selected_scope else "inherited"

    def can_read_owner(self, owner_scope: ScopeRef | None) -> bool:
        if self.deny_all:
            return False
        return self.inventory or owner_is_readable(owner_scope, self.selected_path)

    def can_manage_owner(self, owner_scope: ScopeRef | None) -> bool:
        if self.deny_all or self.inventory:
            return False
        return owner_is_manageable(owner_scope, self.selected_path)


@dataclass(frozen=True, slots=True)
class KnowledgeBaseScopeProjection:
    """Serializable read/manage ceiling carried across one execution.

    This is intentionally separate from a run's optional KB selection.  The
    projection describes account/HQ authority; each executing agent still
    intersects its own durable assignments with that authority.
    """

    authority: KnowledgeBaseScopeAuthority
    effective_kb_ids: frozenset[str] | None = None
    bound_kb_ids: frozenset[str] | None = None
    exact_projection: bool = False
    runtime: bool = False

    def __post_init__(self) -> None:
        if self.authority.inventory:
            raise KnowledgeBaseOwnerError("Operator inventory authority cannot be used for an execution projection")

    def allows(self, *, kb_id: str, owner_scope: ScopeRef | None, manage: bool) -> bool:
        owner_allowed = (
            self.authority.can_manage_owner(owner_scope) if manage else self.authority.can_read_owner(owner_scope)
        )
        if not owner_allowed:
            return False
        if manage:
            return True

        effective_ids = self.effective_kb_ids or frozenset()
        # An explicit list, including [], can only narrow owner authority.
        # Neither runtime mode nor partial-binding metadata may widen it.
        if self.exact_projection or self.effective_kb_ids is not None:
            return kb_id in effective_ids
        if self.runtime:
            return True
        if self.bound_kb_ids is not None:
            return kb_id not in self.bound_kb_ids or kb_id in effective_ids
        return True

    def to_payload(self) -> dict[str, Any]:
        return {
            "selected_path": [ref.model_dump(mode="json") for ref in self.authority.selected_path],
            "inventory": self.authority.inventory,
            "deny_all": self.authority.deny_all,
            "effective_kb_ids": sorted(self.effective_kb_ids) if self.effective_kb_ids is not None else None,
            "bound_kb_ids": sorted(self.bound_kb_ids) if self.bound_kb_ids is not None else None,
            "exact_projection": self.exact_projection,
            "runtime": self.runtime,
        }

    @classmethod
    def from_payload(cls, payload: object) -> KnowledgeBaseScopeProjection:
        if not isinstance(payload, Mapping):
            raise KnowledgeBaseOwnerError("Knowledge-base scope projection must be an object")
        expected = {
            "selected_path",
            "inventory",
            "deny_all",
            "effective_kb_ids",
            "bound_kb_ids",
            "exact_projection",
            "runtime",
        }
        if set(payload) != expected:
            raise KnowledgeBaseOwnerError("Knowledge-base scope projection fields are invalid")
        raw_path = payload["selected_path"]
        if not isinstance(raw_path, Sequence) or isinstance(raw_path, (str, bytes)):
            raise KnowledgeBaseOwnerError("Knowledge-base scope projection path is invalid")
        try:
            path = tuple(ScopeRef.model_validate(ref) for ref in raw_path)
        except ValueError as exc:
            raise KnowledgeBaseOwnerError("Knowledge-base scope projection path is invalid") from exc
        for field_name in ("inventory", "deny_all", "exact_projection", "runtime"):
            if type(payload[field_name]) is not bool:
                raise KnowledgeBaseOwnerError(f"Knowledge-base scope projection {field_name} must be boolean")
        return cls(
            authority=KnowledgeBaseScopeAuthority(
                selected_path=path,
                inventory=cast(bool, payload["inventory"]),
                deny_all=cast(bool, payload["deny_all"]),
            ),
            effective_kb_ids=_optional_exact_id_set(payload["effective_kb_ids"], "effective_kb_ids"),
            bound_kb_ids=_optional_exact_id_set(payload["bound_kb_ids"], "bound_kb_ids"),
            exact_projection=cast(bool, payload["exact_projection"]),
            runtime=cast(bool, payload["runtime"]),
        )


def _optional_exact_id_set(value: object, field_name: str) -> frozenset[str] | None:
    if value is None:
        return None
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise KnowledgeBaseOwnerError(f"Knowledge-base scope projection {field_name} must be a list")
    ids = list(value)
    if any(not isinstance(item, str) or not item or item != item.strip() for item in ids):
        raise KnowledgeBaseOwnerError(f"Knowledge-base scope projection {field_name} contains an invalid id")
    if len(ids) != len(set(ids)):
        raise KnowledgeBaseOwnerError(f"Knowledge-base scope projection {field_name} contains duplicate ids")
    return frozenset(cast(list[str], ids))


__all__ = [
    "KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY",
    "KnowledgeBaseOwnerError",
    "KnowledgeBaseScopeAuthority",
    "KnowledgeBaseScopeProjection",
    "KnowledgeBaseScopeRelation",
    "owner_scope_from_columns",
    "validate_knowledge_base_owner_in_session",
    "runtime_principal_can_read_owner",
    "runtime_principal_can_read_knowledge_base",
]
