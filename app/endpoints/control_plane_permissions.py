"""Shared machine-scope guards for admin control-plane endpoints."""

from __future__ import annotations

from collections.abc import Iterable

from fastapi import HTTPException, status

from app.middleware.auth0_middleware import AuthenticatedPrincipal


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
    if getattr(current_user, "token_use", None) == "runtime_session":
        return False
    if current_user.principal_type != "machine":
        return True
    scopes = set(current_user.token_scopes)
    return scope in scopes or bool(scopes.intersection(admin_scopes))


def require_resource_scope_for_machine(
    current_user: AuthenticatedPrincipal,
    scope: str,
    *,
    admin_scopes: Iterable[str],
) -> None:
    """Require a concrete resource scope for machine principals.

    Human admins are authorized by the endpoint's tenant-admin guard. Machine
    principals need an explicit resource scope because M2M tokens should not
    inherit broad browser-user admin behavior.
    """
    if getattr(current_user, "token_use", None) == "runtime_session":
        raise HTTPException(status_code=403, detail="Runtime sessions cannot modify resource definitions.")
    if has_resource_scope_for_machine(current_user, scope, admin_scopes=admin_scopes):
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"Missing required resource scope: {scope}",
    )


_SKILL_ADMIN_SCOPES = frozenset({"skills:admin", "skills:*"})


def has_skill_scope_for_machine(current_user: AuthenticatedPrincipal, scope: str) -> bool:
    return has_resource_scope_for_machine(current_user, scope, admin_scopes=_SKILL_ADMIN_SCOPES)


def require_skill_scope_for_machine(current_user: AuthenticatedPrincipal, scope: str) -> None:
    require_resource_scope_for_machine(current_user, scope, admin_scopes=_SKILL_ADMIN_SCOPES)


def require_artifact_scope_for_machine(current_user: AuthenticatedPrincipal, scope: str) -> None:
    require_resource_scope_for_machine(current_user, scope, admin_scopes={"artifacts:admin", "artifacts:*"})
