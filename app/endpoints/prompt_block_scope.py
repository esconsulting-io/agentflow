"""Bind Prompt Builder operations to provider-verified Admin selections."""

from fastapi import Request

from app.endpoints.scope_selection import principal_with_verified_scope, resolve_verified_scope_selection
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.context.tool_context import set_auth_principal


async def bind_prompt_block_scope(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> AuthenticatedPrincipal:
    selection = await resolve_verified_scope_selection(request, current_user, scope_label="Prompt blocks")
    if selection is not None:
        provider, path = selection
        current_user = principal_with_verified_scope(current_user, provider_id=provider, scope_path=path)
    set_auth_principal(current_user)
    return current_user
