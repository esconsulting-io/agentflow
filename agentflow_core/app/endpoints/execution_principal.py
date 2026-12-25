"""Resolve the same verified admin funder for execution and budget management."""

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, SecurityScopes

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.scope_selection import (
    principal_with_verified_scope,
    resolve_admin_scope_selection,
    resolve_scoped_budget_principal,
    resolve_scoped_personal_principal,
)
from agentflow_core.app.middleware.auth import get_current_principal, security
from agentflow_core.app.scope_headers import selected_scope_headers_present
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.database.connection import tenant_context
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_partition import bind_request_selected_scope
from agentflow_core.extensions.runtime_session_service import runtime_effective_config_payload
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.scoping.scoped_config_effective_service import ScopedConfigEffectiveService


async def get_execution_principal(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> AuthenticatedPrincipal:
    # Ordinary and machine requests without an admin selection retain their
    # existing identity. Never allow browser headers to replace a sealed Bridge
    # runtime session's scope or funding context.
    if not _has_scope_selection(request):
        return current_user
    if current_user.is_runtime_session:
        raise ApiError(
            403,
            ErrorCode.RUNTIME_SCOPE_OVERRIDE_DENIED,
            "Runtime session scope cannot be overridden by request headers.",
        )
    if request is None:
        raise RuntimeError("scope selection headers require a request")
    selected = await resolve_scoped_budget_principal(request, current_user)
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
        raise ApiError(
            503, ErrorCode.RUNTIME_POLICY_UNAVAILABLE, "Selected runtime policy could not be resolved."
        ) from exc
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
    """Resolve a personal scope authorized by the configured provider."""
    if not _has_scope_selection(request):
        return current_user
    if current_user.is_runtime_session:
        raise ApiError(
            403,
            ErrorCode.RUNTIME_SCOPE_OVERRIDE_DENIED,
            "Runtime session scope cannot be overridden by request headers.",
        )
    if request is None:
        raise RuntimeError("scope selection headers require a request")
    return await resolve_scoped_personal_principal(request, current_user)


async def bind_selected_scope_partition(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> None:
    """Partition conversation state by the admin's verified selection, as chat does.

    Router-level dependency for conversation-state APIs (conversations,
    artifacts, attachments, cancellation). Once partitioning is active, an admin
    request carrying selected-scope headers must create, list, read, and mutate
    only conversations in the same partition that ``POST /agents/{agent_id}/chat``
    resolves for that selection. Without activation or headers it does nothing
    and adds no authentication round trip. Signed runtime sessions keep their
    frozen partition; their endpoints ignore request scope headers as before.
    """
    if not config_settings.RUNTIME_SCOPE_PARTITIONING_ENABLED or not _has_scope_selection(request):
        return
    current_user = await get_current_principal(request, credentials, SecurityScopes())
    if current_user.is_runtime_session:
        return
    # The same admin-only verification chat applies through the budget resolver.
    selection = await resolve_admin_scope_selection(
        request,
        current_user,
        scope_label="Selected",
        admin_detail="Tenant admin permission required for selected scope.",
    )
    if selection is None:
        return
    provider_id, scope_path = selection
    bind_request_selected_scope(
        principal_with_verified_scope(current_user, provider_id=provider_id, scope_path=scope_path)
    )


def _has_scope_selection(request: Request | None) -> bool:
    return selected_scope_headers_present(request)
