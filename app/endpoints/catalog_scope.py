"""Bind catalog operations to verified selection or the frozen runtime path."""

from typing import Annotated

from fastapi import Depends, Request

from app.endpoints.scope_selection import principal_with_verified_scope, resolve_verified_scope_selection
from app.middleware.auth0_middleware import (
    RUNTIME_SESSION_TOKEN_USE,
    AuthenticatedPrincipal,
    get_current_principal,
    get_current_user,
)
from framework.context.tool_context import set_auth_principal
from framework.plugins.contracts import ScopePath


def cached_catalog_scope_selection(
    request: Request, current_user: AuthenticatedPrincipal
) -> tuple[str, ScopePath] | None:
    cached = getattr(request.state, "_agentflow_catalog_selection", None)
    return cached[1] if cached is not None and cached[0] is current_user else None


async def bind_catalog_scope(request: Request, current_user: AuthenticatedPrincipal) -> AuthenticatedPrincipal:
    original_principal = current_user
    selection = None
    if current_user.token_use != RUNTIME_SESSION_TOKEN_USE:
        selection = await resolve_verified_scope_selection(request, current_user, scope_label="Resource catalog")
        if selection is not None:
            provider, path = selection
            current_user = principal_with_verified_scope(current_user, provider_id=provider, scope_path=path)
    request.state._agentflow_catalog_selection = (original_principal, selection)
    set_auth_principal(current_user)
    return current_user


async def get_catalog_principal(
    request: Request,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> AuthenticatedPrincipal:
    return await bind_catalog_scope(request, current_user)


async def get_catalog_inspection_principal(
    request: Request,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> AuthenticatedPrincipal:
    return await bind_catalog_scope(request, current_user)
