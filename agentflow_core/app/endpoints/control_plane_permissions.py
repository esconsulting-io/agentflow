"""Shared machine-scope guards for admin control-plane endpoints."""

from __future__ import annotations

from collections.abc import Iterable

from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal


def has_resource_scope_for_machine(
    current_user: AuthenticatedPrincipal,
    scope: str,
    *,
    admin_scopes: Iterable[str],
) -> bool:
    """Return whether the principal may write resource definitions under ``scope``.

    Runtime sessions never may. Human principals pass here and are authorized
    by the endpoint's tenant-admin guard; machine principals need ``scope`` or
    one of ``admin_scopes``.
    """
    if current_user.is_runtime_session:
        return False
    if not current_user.is_machine:
        return True
    scopes = set(current_user.token_scopes)
    return scope in scopes or bool(scopes.intersection(admin_scopes))


def require_resource_scope_for_machine(
    current_user: AuthenticatedPrincipal,
    scope: str,
    *,
    admin_scopes: Iterable[str],
    scope_kind: str = "resource",
) -> None:
    """Require a concrete resource scope for machine principals.

    ``scope_kind`` names the scope in the refusal ("Missing required tool scope: …").

    Human admins are authorized by the endpoint's tenant-admin guard. Machine
    principals need an explicit resource scope because M2M tokens should not
    inherit broad browser-user admin behavior.
    """
    if current_user.is_runtime_session:
        raise ApiError(
            403, ErrorCode.RUNTIME_RESOURCE_WRITE_DENIED, "Runtime sessions cannot modify resource definitions."
        )
    if has_resource_scope_for_machine(current_user, scope, admin_scopes=admin_scopes):
        return

    raise ApiError(403, ErrorCode.RESOURCE_SCOPE_REQUIRED, f"Missing required {scope_kind} scope: {scope}")


_SKILL_ADMIN_SCOPES = frozenset({"skills:admin", "skills:*"})


def has_skill_scope_for_machine(current_user: AuthenticatedPrincipal, scope: str) -> bool:
    return has_resource_scope_for_machine(current_user, scope, admin_scopes=_SKILL_ADMIN_SCOPES)


def has_artifact_scope_for_machine(current_user: AuthenticatedPrincipal, scope: str) -> bool:
    return has_resource_scope_for_machine(current_user, scope, admin_scopes={"artifacts:admin", "artifacts:*"})
