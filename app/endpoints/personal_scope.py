"""Resolve an exact personal Wiki/Memory partition for API requests."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, Request, status

from app.api_errors import ApiError
from app.endpoints.execution_principal import get_scoped_personal_principal
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE, AuthenticatedPrincipal, get_current_user
from config import settings
from framework.error_codes import ErrorCode
from framework.execution.runtime_partition import (
    PERSONAL_SCOPE_REQUIRED_DETAIL,
    current_runtime_scope_partition,
    selected_scope_partition,
)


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
    # Agent chat resolves the same helper, so settings and in-chat tools share one partition.
    scope_partition_key = selected_scope_partition(principal)
    if scope_partition_key is not None:
        return PersonalResourceContext(principal=principal, scope_partition_key=scope_partition_key)
    raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.PERSONAL_SCOPE_REQUIRED, PERSONAL_SCOPE_REQUIRED_DETAIL)
