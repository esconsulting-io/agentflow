"""Provider-neutral knowledge-base ownership relations.

An explicit owner is the maximum visibility boundary. Bindings and ordinary
content permissions may narrow access later, but a missing owner never grants
product-wide access.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import os
from typing import Any, Literal, cast

from sqlalchemy.ext.asyncio import AsyncSession

from framework.plugins.contracts import ScopeRef, ScopeWriteRequest
from framework.services.scope_lifecycle import validate_scope_writes_in_session

KnowledgeBaseScopeRelation = Literal["unknown", "local", "inherited", "out_of_scope"]
KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY = "knowledge_base_scope"
KNOWLEDGE_BASE_SCOPE_ENFORCEMENT_ENV = "AGENTFLOW_KB_SCOPE_ENFORCEMENT"
KnowledgeBaseScopeEnforcementMode = Literal["compatible", "strict_creation", "strict"]
_SCOPE_ENFORCEMENT_MODES = frozenset({"compatible", "strict_creation", "strict"})


class KnowledgeBaseOwnerError(ValueError):
    """Persisted or resolved ownership data is incomplete or inconsistent."""


class KnowledgeBaseScopeEnforcementError(RuntimeError):
    """The configured KB rollout phase is invalid and access must fail closed."""


async def validate_knowledge_base_owner_in_session(session: AsyncSession, owner_scope: ScopeRef | None) -> None:
    """Guard an owned write without confusing provider rejection with ingestion errors."""
    if owner_scope is not None:
        try:
            await validate_scope_writes_in_session(session, (ScopeWriteRequest(scope=owner_scope),))
        except ValueError:
            raise KnowledgeBaseOwnerError("Scope is unavailable") from None


def knowledge_base_scope_enforcement_mode() -> KnowledgeBaseScopeEnforcementMode:
    """Return the rollout phase shared by HTTP requests and background workers."""
    mode = os.getenv(KNOWLEDGE_BASE_SCOPE_ENFORCEMENT_ENV, "compatible").strip().lower()
    if mode not in _SCOPE_ENFORCEMENT_MODES:
        raise KnowledgeBaseScopeEnforcementError(
            f"{KNOWLEDGE_BASE_SCOPE_ENFORCEMENT_ENV} must be compatible, strict_creation, or strict"
        )
    return cast(KnowledgeBaseScopeEnforcementMode, mode)


def strict_knowledge_base_creation_enabled() -> bool:
    return knowledge_base_scope_enforcement_mode() in {"strict_creation", "strict"}


def strict_knowledge_base_reads_enabled() -> bool:
    return knowledge_base_scope_enforcement_mode() == "strict"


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
    from framework.context.tool_context import get_knowledge_base_scope
    from framework.execution.scoped_runtime import has_runtime_scope_context

    projection = get_knowledge_base_scope()
    if projection is not None:
        if not projection.authority.can_read_owner(owner_scope):
            return False
        if not has_runtime_scope_context(principal):
            return True
    if not has_runtime_scope_context(principal):
        return owner_scope is None
    selected_path = scope_refs_from_runtime_path(getattr(principal, "runtime_scope_path", ()))
    return bool(selected_path) and KnowledgeBaseScopeAuthority(selected_path=selected_path).can_read_owner(owner_scope)


def runtime_principal_can_read_knowledge_base(principal: object, kb_id: str, owner_scope: ScopeRef | None) -> bool:
    """Intersect the principal's owner ceiling with a saved execution projection."""
    from framework.context.tool_context import get_knowledge_base_scope
    from framework.execution.scoped_runtime import has_runtime_scope_context

    if not runtime_principal_can_read_owner(principal, owner_scope):
        return False
    projection = get_knowledge_base_scope()
    if projection is not None:
        return projection.allows(kb_id=kb_id, owner_scope=owner_scope, manage=False)
    return not strict_knowledge_base_reads_enabled() or has_runtime_scope_context(principal)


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
    "KNOWLEDGE_BASE_SCOPE_ENFORCEMENT_ENV",
    "KnowledgeBaseOwnerError",
    "KnowledgeBaseScopeAuthority",
    "KnowledgeBaseScopeEnforcementError",
    "KnowledgeBaseScopeEnforcementMode",
    "KnowledgeBaseScopeProjection",
    "KnowledgeBaseScopeRelation",
    "knowledge_base_scope_enforcement_mode",
    "owner_scope_from_columns",
    "scope_refs_from_runtime_path",
    "strict_knowledge_base_creation_enabled",
    "strict_knowledge_base_reads_enabled",
    "validate_knowledge_base_owner_in_session",
    "runtime_principal_can_read_owner",
    "runtime_principal_can_read_knowledge_base",
]
