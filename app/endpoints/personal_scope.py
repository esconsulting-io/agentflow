"""Resolve an exact personal Wiki/Memory partition for API requests."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status

from app.endpoints.execution_principal import get_scoped_personal_principal
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE, AuthenticatedPrincipal, get_current_user
from config import settings
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition


@dataclass(frozen=True, slots=True)
class PersonalResourceContext:
    principal: AuthenticatedPrincipal
    scope_partition_key: str | None


async def get_personal_resource_context(
    request: Request,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> PersonalResourceContext:
    """Resolve a frozen runtime scope or a provider-verified selected scope."""
    if current_user.token_use == RUNTIME_SESSION_TOKEN_USE:
        principal = await get_scoped_personal_principal(request, current_user)
        return PersonalResourceContext(
            principal=principal,
            scope_partition_key=current_runtime_scope_partition(),
        )
    if not settings.RUNTIME_SCOPE_PARTITIONING_ENABLED:
        return PersonalResourceContext(principal=current_user, scope_partition_key=None)
    principal = await get_scoped_personal_principal(request, current_user)
    if principal.runtime_scope_path:
        return PersonalResourceContext(
            principal=principal,
            scope_partition_key=canonical_scope_partition(
                principal.tenant_name,
                list(principal.runtime_scope_path),
            ),
        )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="A verified selected scope is required for personal Wiki and Memory.",
    )
