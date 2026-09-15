"""Resolve the same verified admin funder for execution and budget management."""

from fastapi import HTTPException, Request

from app.endpoints.budget import _resolve_scoped_budget_principal
from framework.identity.principal import AuthenticatedPrincipal


async def get_execution_principal(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> AuthenticatedPrincipal:
    # Ordinary and machine requests without an admin selection retain their
    # existing identity. Never allow browser headers to replace a sealed Bridge
    # runtime session's scope or funding context.
    if request is None or not any(
        header in request.headers
        for header in ("x-agentflow-scope-provider", "x-agentflow-scope-type", "x-agentflow-scope-id")
    ):
        return current_user
    if current_user.token_use == "runtime_session":
        raise HTTPException(status_code=403, detail="Runtime session scope cannot be overridden by request headers.")
    return await _resolve_scoped_budget_principal(request, current_user)
