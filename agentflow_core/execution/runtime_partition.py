"""Canonical runtime scope partition helpers.

Three sources can name the partition of the current execution, checked in
this order:

1. An explicit binding for background work that outlives its request, taken
   from the durable conversation the work belongs to.
2. A signed runtime session, whose partition was frozen when it was minted.
3. Once activation is on, a provider-verified selected scope for an ordinary
   (for example admin) request principal: either carried on the principal by
   chat execution, or recorded for the request by conversation-state routers.
   This is the same canonical partition that personal Wiki and Memory
   settings requests use.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from agentflow_core.config.settings import settings
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.conversation_scope import ConversationCreationScope, ConversationScopeSegment
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.plugins.contracts import PersonalScopePolicy, ScopeRef
from agentflow_core.plugins.registry import plugin_registry

PERSONAL_SCOPE_REQUIRED_DETAIL = "A verified selected scope is required for personal Wiki and Memory."


class PersonalScopePartitionRequired(PermissionError):
    """Activated personal Wiki/Memory access has no verified scope partition."""


@dataclass(frozen=True, slots=True)
class PersonalScopePartition:
    """The storage partition of one user's personal Wiki/Memory data.

    ``scope_partition_key=None`` addresses the legacy unpartitioned namespace.
    """

    scope_partition_key: str | None

    def __post_init__(self) -> None:
        value = self.scope_partition_key
        if value is not None and (not isinstance(value, str) or not value or value != value.strip()):
            raise ValueError("scope_partition_key must be a non-empty exact string or null")

    @classmethod
    def current(cls) -> PersonalScopePartition:
        """The partition of the current execution; raises ``PersonalScopePartitionRequired`` like the runtime."""
        return cls(current_personal_scope_partition())


@dataclass(frozen=True, slots=True)
class _BoundScopePartition:
    scope_partition_key: str | None
    creation_scope: ConversationCreationScope | None = None


_bound_scope_partition: ContextVar[_BoundScopePartition | None] = ContextVar("bound_scope_partition", default=None)


@dataclass(frozen=True, slots=True)
class _RequestSelectedScope:
    principal_key: tuple[str, str]
    provider: str
    scope_path: tuple[dict[str, Any], ...]


# Recorded separately from the auth principal so a later re-authentication in the
# same request, which rebinds the unscoped principal, cannot drop the selection.
_request_selected_scope: ContextVar[_RequestSelectedScope | None] = ContextVar("request_selected_scope", default=None)


def _principal_key(principal: AuthenticatedPrincipal) -> tuple[str, str]:
    # Internal proxy principals carry the same verified human identity across
    # queued work, but use a different token_use than the authenticated request.
    return (principal.tenant_name, principal.user_id)


def bind_request_selected_scope(principal: AuthenticatedPrincipal) -> None:
    """Record a provider-verified selected scope for the rest of this request.

    Only the principal it was verified for inherits it; any other principal
    that the request later acts as (for example a service principal) does not.
    """
    provider = principal.runtime_provider
    if principal.is_runtime_session:
        raise ValueError("Signed runtime sessions carry their own frozen partition.")
    if not isinstance(provider, str) or not provider or not principal.runtime_scope_path:
        raise ValueError("A request selected scope requires a verified provider and scope path.")
    _request_selected_scope.set(
        _RequestSelectedScope(
            principal_key=_principal_key(principal),
            provider=provider,
            scope_path=tuple(principal.runtime_scope_path),
        )
    )


def clear_request_selected_scope_for_testing() -> None:
    """Forget the request selected scope between tests."""
    _request_selected_scope.set(None)


def _verified_selection(principal: AuthenticatedPrincipal) -> tuple[dict[str, Any], ...]:
    provider = principal.runtime_provider
    if isinstance(provider, str) and provider and principal.runtime_scope_path:
        return tuple(principal.runtime_scope_path)
    selected = _request_selected_scope.get()
    if selected is not None and selected.principal_key == _principal_key(principal):
        return selected.scope_path
    return ()


def verified_scope_path(principal: AuthenticatedPrincipal) -> tuple[ScopeRef, ...]:
    """The authenticated path ceiling, independent of physical partition activation."""
    raw = principal.runtime_scope_path if principal.is_runtime_session else _verified_selection(principal)
    path = tuple(
        ScopeRef(provider=ref["provider"], scope_type=ref["scopeType"], scope_id=ref["scopeId"]) for ref in raw
    )
    if len(path) > 32 or any(
        not value or value != value.strip() for ref in path for value in (ref.provider, ref.scope_type, ref.scope_id)
    ):
        raise ValueError("Verified scope path requires exact bounded references")
    return path


@contextmanager
def bound_scope_partition(
    scope_partition_key: str | None, *, creation_scope: ConversationCreationScope | None = None
) -> Iterator[None]:
    """Run background work in the exact partition of the conversation it serves.

    ``None`` deliberately addresses the legacy namespace of an unpartitioned
    conversation; it is not the same as having no binding.
    """
    if scope_partition_key is not None and (
        not isinstance(scope_partition_key, str)
        or not scope_partition_key
        or scope_partition_key != scope_partition_key.strip()
    ):
        raise ValueError("scope_partition_key must be a non-empty exact string or null")
    token = _bound_scope_partition.set(_BoundScopePartition(scope_partition_key, creation_scope))
    try:
        yield
    finally:
        _bound_scope_partition.reset(token)


def selected_scope_partition(principal: AuthenticatedPrincipal) -> str | None:
    """Return the canonical partition of an activated, provider-verified selected scope.

    Only verified scope selection places a scope path on an ordinary request
    principal or records one for the request, so its presence is the
    verification signal. Signed runtime sessions carry their own frozen
    partition and are never resolved here.
    """
    if principal.is_runtime_session or not settings.RUNTIME_SCOPE_PARTITIONING_ENABLED:
        return None
    scope_path = _verified_selection(principal)
    if not scope_path:
        return None
    return canonical_scope_partition(principal.tenant_name, list(scope_path))


def _signed_session_partition(principal: AuthenticatedPrincipal) -> str | None:
    if principal.token_claims.get("scope_partition_enforced") is not True:
        return None
    value = principal.token_claims.get("scope_partition")
    if not isinstance(value, str) or not value or value != value.strip():
        raise RuntimeError("Authenticated runtime principal is missing its canonical scope partition.")
    return value


def current_runtime_scope_partition() -> str | None:
    """Return the exact partition of the current execution, or ``None`` for legacy storage."""
    bound = _bound_scope_partition.get()
    if bound is not None:
        return bound.scope_partition_key
    principal = get_auth_principal()
    if principal is None:
        return None
    if principal.is_runtime_session:
        return _signed_session_partition(principal)
    return selected_scope_partition(principal)


def current_runtime_creation_scope(tenant_name: str | None, partition: str | None) -> ConversationCreationScope | None:
    """Snapshot only the verified path that agrees with the inserted partition.

    A background binding without a path deliberately stays unresolved; ambient
    request selection must never attribute a different conversation's work.
    """
    if partition is None or tenant_name is None:
        return None
    bound = _bound_scope_partition.get()
    if bound is not None:
        scope = bound.creation_scope
        raw_path = (
            []
            if scope is None
            else [{"provider": s.provider, "scopeType": s.scope_type, "scopeId": s.scope_id} for s in scope.path]
        )
    else:
        principal = get_auth_principal()
        raw_path = [] if principal is None else list(_verified_selection(principal))
        scope = (
            None
            if not raw_path
            else ConversationCreationScope(
                path=[
                    ConversationScopeSegment(
                        provider=s["provider"],
                        scope_type=s["scopeType"],
                        scope_id=s["scopeId"],
                        display_name=s.get("displayName"),
                    )
                    for s in raw_path
                ]
            )
        )
    if scope is None or canonical_scope_partition(tenant_name, raw_path) != partition:
        return None
    return scope


def current_personal_scope_partition() -> str | None:
    """Return the personal Wiki/Memory partition, failing closed once activation is on.

    An activated ordinary request without a verified, eligible selection must
    never fall back to the legacy namespace. Signed runtime sessions and
    explicit background bindings keep the partition they already carry.
    """
    bound = _bound_scope_partition.get()
    if bound is not None:
        return bound.scope_partition_key
    principal = get_auth_principal()
    if principal is not None and principal.is_runtime_session:
        return _signed_session_partition(principal)
    if not settings.RUNTIME_SCOPE_PARTITIONING_ENABLED:
        return None
    if principal is None:
        raise PersonalScopePartitionRequired(PERSONAL_SCOPE_REQUIRED_DETAIL)
    scope_path = _verified_selection(principal)
    if not scope_path:
        raise PersonalScopePartitionRequired(PERSONAL_SCOPE_REQUIRED_DETAIL)
    leaf = scope_path[-1]
    try:
        scope = ScopeRef(provider=leaf["provider"], scope_type=leaf["scopeType"], scope_id=leaf["scopeId"])
        resolver = plugin_registry.get_scope_resolver(scope.provider)
        if isinstance(resolver, PersonalScopePolicy):
            if resolver.require_personal_scope_partition(scope=scope) is not None:
                raise ValueError("Unexpected personal partition answer")
        elif scope.scope_type not in {"account", "hq"}:
            raise PersonalScopePartitionRequired("Personal Wiki and Memory require a verified account or HQ scope.")
    except PersonalScopePartitionRequired:
        raise
    except Exception as exc:
        raise PersonalScopePartitionRequired(PERSONAL_SCOPE_REQUIRED_DETAIL) from exc
    partition = selected_scope_partition(principal)
    if partition is None:
        raise PersonalScopePartitionRequired(PERSONAL_SCOPE_REQUIRED_DETAIL)
    return partition
