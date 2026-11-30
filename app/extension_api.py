"""FastAPI authentication and request context for installation-owned routes."""

from app.agent_catalog import require_main_agent
from app.endpoints.attachment_access import get_authorized_attachment_metadata
from app.endpoints.execution_principal import bind_selected_scope_partition
from app.endpoints.principal_guards import require_scoped_machine_principal
from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, get_current_user, security

__all__ = [
    "AuthenticatedPrincipal",
    "bind_selected_scope_partition",
    "get_authorized_attachment_metadata",
    "get_current_principal",
    "get_current_user",
    "require_main_agent",
    "require_scoped_machine_principal",
    "security",
    "set_request_tool_context",
]
