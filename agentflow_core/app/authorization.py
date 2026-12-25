"""The central route authorization policy registry (rulebook SEC-2).

Every route that mutates state (POST, PUT, PATCH, DELETE) declares who may call it by depending on
``authorize(<policy>)``, where ``<policy>`` comes from this module. ``tests/unit/app/test_route_authorization.py``
fails any mutating route that does not, and the extension mounter holds extension routes to the same rule.

``authorize`` wraps the route's own authentication dependency instead of choosing one, so adopting a policy never
changes how a caller is authenticated (user path, principal path, delegated scopes, custom principal resolvers):

    @router.post("/things", dependencies=[authorize(TENANT_ADMIN, detail="Only tenant admins can create things.")])

    async def update_thing(current_user: Annotated[AuthenticatedPrincipal, authorize(TENANT_ADMIN)]): ...

Two kinds of policy exist:

- *Gate* policies decide at the route: the dependency raises 403 before the handler runs.
- *Delegated* policies (``RESOURCE_ACCESS``, ``CALLER_OWNED``, ``READ_ONLY``) record that the route's authorization
  is decided by the resource it addresses: the handler or service checks ownership or scope access to that
  resource, and any authenticated principal may reach it. Declaring one is a claim a reviewer can check, not a
  check in itself.

Add a policy here, with its semantics, rather than writing a per-module admin helper.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from fastapi import Depends, status
from fastapi.params import Depends as DependsParam

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.control_plane_permissions import has_resource_scope_for_machine
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.authorization import (
    is_dev_bypass_principal,
    principal_can_administer_agent_resources,
    principal_can_author_agent_resources,
    principal_has_scope,
    principal_is_signed_in_member,
    principal_is_tenant_admin,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal

POLICY_MARKER: Final = "__agentflow_authorization_policy__"


@dataclass(frozen=True, slots=True)
class AuthorizationPolicy:
    """A named rule deciding whether an authenticated principal may call a route."""

    id: str
    summary: str
    default_detail: str
    check: Callable[[AuthenticatedPrincipal], bool]
    delegated: bool = False


def _always(_: AuthenticatedPrincipal) -> bool:
    return True


def _is_human(principal: AuthenticatedPrincipal) -> bool:
    return principal.principal_kind == "human"


TENANT_ADMIN: Final = AuthorizationPolicy(
    id="tenant_admin",
    summary="User or machine principal with the signed agentflow:admin scope (or the local-dev bypass user).",
    default_detail="Tenant admin permission required.",
    check=principal_is_tenant_admin,
)
AGENT_RESOURCE_ADMIN: Final = AuthorizationPolicy(
    id="agent_resource_admin",
    summary="Tenant admin that is not a runtime-session token; the local developer only as the default dev user.",
    default_detail="Tenant admin permission required.",
    check=principal_can_administer_agent_resources,
)
HUMAN_USER: Final = AuthorizationPolicy(
    id="human_user",
    summary="Any user principal; machine and auth-service principals are refused.",
    default_detail="This endpoint requires a user token.",
    check=_is_human,
)
HUMAN_MEMBER: Final = AuthorizationPolicy(
    id="human_member",
    summary="A user principal acting directly: never a runtime-session token.",
    default_detail="This endpoint requires a signed-in user.",
    check=principal_is_signed_in_member,
)
AGENT_AUTHOR: Final = AuthorizationPolicy(
    id="agent_author",
    summary=(
        "A user principal acting directly, or an agent-resource admin. Routes that change one agent also require "
        "the caller to be that agent's creator or an admin."
    ),
    default_detail="A signed-in user is required.",
    check=principal_can_author_agent_resources,
)
RESOURCE_ACCESS: Final = AuthorizationPolicy(
    id="resource_access",
    summary="Delegated: the handler or service checks the caller's access to the addressed resource.",
    default_detail="Permission denied.",
    check=_always,
    delegated=True,
)
CALLER_OWNED: Final = AuthorizationPolicy(
    id="caller_owned",
    summary="Delegated: the route reads or writes only records keyed by the caller's own principal.",
    default_detail="Permission denied.",
    check=_always,
    delegated=True,
)

READ_ONLY: Final = AuthorizationPolicy(
    id="read_only",
    summary="Delegated: a POST that only carries a query or validation body and changes nothing.",
    default_detail="Permission denied.",
    check=_always,
    delegated=True,
)

POLICIES: Final[Mapping[str, AuthorizationPolicy]] = {
    policy.id: policy
    for policy in (
        TENANT_ADMIN,
        AGENT_RESOURCE_ADMIN,
        HUMAN_USER,
        HUMAN_MEMBER,
        AGENT_AUTHOR,
        RESOURCE_ACCESS,
        CALLER_OWNED,
        READ_ONLY,
    )
}

# Families parameterized by one OAuth scope; the instance id is ``<family>:<scope>``.
MACHINE_SCOPE_FAMILY: Final = "machine_scope"
MACHINE_ONLY_SCOPE_FAMILY: Final = "machine_only_scope"
RESOURCE_WRITER_FAMILY: Final = "resource_writer"
RESOURCE_AUTHOR_FAMILY: Final = "resource_author"
USER_OR_MACHINE_SCOPE_FAMILY: Final = "user_or_machine_scope"
SCOPE_OR_TENANT_ADMIN_FAMILY: Final = "scope_or_tenant_admin"
POLICY_FAMILIES: Final = frozenset(
    {
        MACHINE_SCOPE_FAMILY,
        MACHINE_ONLY_SCOPE_FAMILY,
        USER_OR_MACHINE_SCOPE_FAMILY,
        SCOPE_OR_TENANT_ADMIN_FAMILY,
        RESOURCE_WRITER_FAMILY,
        RESOURCE_AUTHOR_FAMILY,
    }
)


def machine_scope(scope: str) -> AuthorizationPolicy:
    """A machine token carrying ``scope`` (the local-dev bypass user also passes)."""

    def check(principal: AuthenticatedPrincipal) -> bool:
        if is_dev_bypass_principal(principal):
            return True
        return principal.is_machine and principal_has_scope(principal, scope)

    return AuthorizationPolicy(
        id=f"{MACHINE_SCOPE_FAMILY}:{scope}",
        summary=f"Machine token with {scope}.",
        default_detail=f"Machine token is missing required scope: {scope}",
        check=check,
    )


def machine_only_scope(scope: str) -> AuthorizationPolicy:
    """A machine token carrying ``scope``; unlike ``machine_scope``, the local-dev bypass user is refused too."""

    def check(principal: AuthenticatedPrincipal) -> bool:
        return principal.is_machine and principal_has_scope(principal, scope)

    return AuthorizationPolicy(
        id=f"{MACHINE_ONLY_SCOPE_FAMILY}:{scope}",
        summary=f"Machine token with {scope}; never a user.",
        default_detail=f"Machine token is missing required scope: {scope}",
        check=check,
    )


def resource_writer(write_scope: str, *admin_scopes: str) -> AuthorizationPolicy:
    """``AGENT_RESOURCE_ADMIN`` for resource definitions; a machine token also needs ``write_scope`` or an admin scope.

    ``admin_scopes`` are the resource's umbrella scopes, e.g. ``"tools:admin", "tools:*"``.
    """

    def check(principal: AuthenticatedPrincipal) -> bool:
        return principal_can_administer_agent_resources(principal) and has_resource_scope_for_machine(
            principal, write_scope, admin_scopes=admin_scopes
        )

    return AuthorizationPolicy(
        id=f"{RESOURCE_WRITER_FAMILY}:{write_scope}",
        summary=f"Agent-resource admin; a machine token also needs {write_scope} or {', '.join(admin_scopes)}.",
        default_detail="Tenant admin permission required.",
        check=check,
    )


def resource_author(write_scope: str, *admin_scopes: str) -> AuthorizationPolicy:
    """``AGENT_AUTHOR`` for a resource type users may own; a machine token also needs ``write_scope`` or an admin scope.

    The route still decides ownership of the addressed resource: its creator or an admin may change it.
    """

    def check(principal: AuthenticatedPrincipal) -> bool:
        return principal_can_author_agent_resources(principal) and has_resource_scope_for_machine(
            principal, write_scope, admin_scopes=admin_scopes
        )

    return AuthorizationPolicy(
        id=f"{RESOURCE_AUTHOR_FAMILY}:{write_scope}",
        summary=f"Signed-in user or agent-resource admin; a machine token also needs {write_scope}.",
        default_detail="A signed-in user is required.",
        check=check,
    )


def user_or_machine_scope(scope: str) -> AuthorizationPolicy:
    """Any user principal, or a machine token carrying ``scope``."""

    def check(principal: AuthenticatedPrincipal) -> bool:
        if principal.principal_kind == "human":
            return True
        return principal.is_machine and principal_has_scope(principal, scope)

    return AuthorizationPolicy(
        id=f"{USER_OR_MACHINE_SCOPE_FAMILY}:{scope}",
        summary=f"User principal, or machine token with {scope}.",
        default_detail="Permission denied.",
        check=check,
    )


def scope_or_tenant_admin(scope: str) -> AuthorizationPolicy:
    """A user or machine principal carrying ``scope`` or tenant-admin authority."""

    def check(principal: AuthenticatedPrincipal) -> bool:
        if principal.principal_kind not in {"human", "service"}:
            return False
        return principal_has_scope(principal, scope) or principal_is_tenant_admin(principal)

    return AuthorizationPolicy(
        id=f"{SCOPE_OR_TENANT_ADMIN_FAMILY}:{scope}",
        summary=f"User or machine principal with {scope} or tenant admin.",
        default_detail="Permission denied.",
        check=check,
    )


def is_registered(policy: AuthorizationPolicy) -> bool:
    """True for a registry policy or an instance of a registered scope family."""
    family, _, scope = policy.id.partition(":")
    if scope:
        return family in POLICY_FAMILIES
    return POLICIES.get(policy.id) is policy


def authorize(
    policy: AuthorizationPolicy,
    *,
    detail: str | None = None,
    code: ErrorCode = ErrorCode.PERMISSION_DENIED,
    principal: DependsParam | None = None,
) -> Any:
    """A FastAPI dependency that authenticates through ``principal`` and then applies ``policy``.

    ``principal`` is the route's authentication dependency (default ``Depends(get_current_user)``); pass the same
    one the handler already uses so FastAPI resolves it once. The dependency returns the principal, so it can stand
    in for the handler's principal parameter.

    A delegated policy given no ``principal`` is a marker only: it returns ``None`` and adds no dependency.

    A refusal is an ``ApiError`` 403 with ``code`` and ``detail`` as its message (default: the policy's). The older
    per-module helpers raised ``HTTPException``, whose body also carries the legacy ``detail`` key; a route moving
    from one of those to a policy loses that key (ERR-1).
    """
    if not is_registered(policy):
        raise ValueError(f"authorization policy {policy.id!r} is not in the app.authorization registry")
    if policy.delegated and principal is None:
        # A delegated policy decides nothing at the route, so it adds no authentication dependency of its own:
        # the route keeps exactly the principal dependency it already has.
        async def declaration() -> None:
            return None

        declaration.__name__ = f"authorize_{policy.id}"
        setattr(declaration, POLICY_MARKER, policy)
        return Depends(declaration)
    auth: Any = principal if principal is not None else Depends(get_current_user)
    message = detail or policy.default_detail

    async def dependency(current: AuthenticatedPrincipal = auth) -> AuthenticatedPrincipal:
        if policy.check(current):
            return current
        raise ApiError(status.HTTP_403_FORBIDDEN, code, message)

    dependency.__name__ = f"authorize_{policy.id.replace(':', '_').replace('-', '_')}"
    setattr(dependency, POLICY_MARKER, policy)
    return Depends(dependency)


def declared_policies(dependant: Any) -> list[AuthorizationPolicy]:
    """Every registry policy in a FastAPI dependant tree, outermost first."""
    found: list[AuthorizationPolicy] = []
    policy = getattr(dependant.call, POLICY_MARKER, None)
    if isinstance(policy, AuthorizationPolicy):
        found.append(policy)
    for child in dependant.dependencies:
        found.extend(declared_policies(child))
    return found


__all__ = [
    "AGENT_AUTHOR",
    "AGENT_RESOURCE_ADMIN",
    "CALLER_OWNED",
    "HUMAN_MEMBER",
    "HUMAN_USER",
    "POLICIES",
    "READ_ONLY",
    "RESOURCE_ACCESS",
    "TENANT_ADMIN",
    "AuthorizationPolicy",
    "authorize",
    "declared_policies",
    "is_registered",
    "machine_only_scope",
    "machine_scope",
    "resource_author",
    "resource_writer",
    "scope_or_tenant_admin",
    "user_or_machine_scope",
]
