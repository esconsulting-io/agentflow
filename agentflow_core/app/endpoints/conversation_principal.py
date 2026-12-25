"""Authentication and the route policy shared by the conversation APIs (SEC-2)."""

from fastapi import Depends, Security

from agentflow_core.app.authorization import authorize, user_or_machine_scope
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_CONVERSATIONS_SCOPE,
    require_user_or_scoped_machine_principal,
)
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal

_CONVERSATION_API_ACCESS_DETAIL = (
    "Machine principals require the 'agentflow:conversations' scope for conversation APIs."
)


async def resolve_conversation_principal(
    current_principal: AuthenticatedPrincipal = Security(
        get_current_principal,
        scopes=[MACHINE_CONVERSATIONS_SCOPE],
    ),
) -> AuthenticatedPrincipal:
    """Authenticate conversation APIs, including scoped M2M delegated-user calls; authorizes nothing."""
    return current_principal


async def get_conversation_principal(
    current_principal: AuthenticatedPrincipal = Depends(resolve_conversation_principal),
) -> AuthenticatedPrincipal:
    """Authenticate user-owned conversation APIs, including scoped M2M delegated-user calls."""
    _require_conversation_api_access(current_principal)
    return current_principal


# Mutating conversation routes: a user, or a machine token with the conversations scope (SEC-2).
ConversationWriter = authorize(
    user_or_machine_scope(MACHINE_CONVERSATIONS_SCOPE),
    detail=_CONVERSATION_API_ACCESS_DETAIL,
    principal=Depends(resolve_conversation_principal),
)


def _require_conversation_api_access(current_principal: AuthenticatedPrincipal) -> None:
    require_user_or_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_CONVERSATIONS_SCOPE,
        detail=_CONVERSATION_API_ACCESS_DETAIL,
    )
