"""FastAPI authentication, request context and coded errors for installation-owned routes."""

from app.agent_catalog import require_main_agent
from app.api_errors import ApiError
from app.endpoints.attachment_access import get_authorized_attachment_metadata
from app.endpoints.execution_principal import bind_selected_scope_partition
from app.endpoints.principal_guards import require_scoped_machine_principal, require_tenant_admin_principal
from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth import get_current_principal, get_current_user, security
from framework.error_codes import ErrorCode
from framework.extension_error_codes import ExtensionErrorCode, define_error_code
from framework.identity.principal import AuthenticatedPrincipal

__all__ = [
    "ApiError",
    "AuthenticatedPrincipal",
    "ErrorCode",
    "ExtensionErrorCode",
    "bind_selected_scope_partition",
    "define_error_code",
    "get_authorized_attachment_metadata",
    "get_current_principal",
    "get_current_user",
    "require_main_agent",
    "require_scoped_machine_principal",
    "require_tenant_admin_principal",
    "security",
    "set_request_tool_context",
]
