"""Resolve the same verified admin funder for execution and budget management."""

from fastapi import HTTPException, Request

from app.endpoints.budget import _resolve_scoped_budget_principal
from app.endpoints.scope_selection import resolve_scoped_personal_principal
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE
from app.scope_headers import selected_scope_headers_present
from framework.database.connection import tenant_context
from framework.identity.principal import AuthenticatedPrincipal
from framework.plugins.contracts import ScopeRef
from framework.services.runtime_session_service import runtime_effective_config_payload
from framework.services.scoped_config_effective_service import ScopedConfigEffectiveService


async def get_execution_principal(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> AuthenticatedPrincipal:
    # Ordinary and machine requests without an admin selection retain their
    # existing identity. Never allow browser headers to replace a sealed Bridge
    # runtime session's scope or funding context.
    if not _has_scope_selection(request):
        return current_user
    if current_user.token_use == RUNTIME_SESSION_TOKEN_USE:
        raise HTTPException(status_code=403, detail="Runtime session scope cannot be overridden by request headers.")
    assert request is not None
    selected = await _resolve_scoped_budget_principal(request, current_user)
    path = tuple(
        ScopeRef(provider=scope["provider"], scope_type=scope["scopeType"], scope_id=scope["scopeId"])
        for scope in selected.runtime_scope_path
    )
    try:
        if selected.runtime_provider is None or not path:
            raise ValueError("Selected runtime scope is missing")
        async with tenant_context(selected.tenant_name):
            effective = await ScopedConfigEffectiveService().get_effective_config(
                provider=selected.runtime_provider,
                path=path,
            )
        detail = runtime_effective_config_payload(effective)
        if detail is None:
            raise ValueError("Selected runtime policy is missing")
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Selected runtime policy could not be resolved.") from exc
    return selected.model_copy(
        update={
            "runtime_effective_config": detail["config"],
            "runtime_context": {**selected.runtime_context, "effectiveConfigDetail": detail},
        }
    )


async def get_scoped_personal_principal(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> AuthenticatedPrincipal:
    """Resolve an admin-selected or signed-account-bound personal scope."""
    if not _has_scope_selection(request):
        return current_user
    if current_user.token_use == RUNTIME_SESSION_TOKEN_USE:
        raise HTTPException(status_code=403, detail="Runtime session scope cannot be overridden by request headers.")
    assert request is not None
    return await resolve_scoped_personal_principal(request, current_user)


def _has_scope_selection(request: Request | None) -> bool:
    return selected_scope_headers_present(request)
