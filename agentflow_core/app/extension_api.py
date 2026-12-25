"""FastAPI authentication, request context and coded errors for installation-owned routes."""

from agentflow_core.app.agent_catalog import require_main_agent
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.attachment_access import get_authorized_attachment_metadata
from agentflow_core.app.endpoints.execution_principal import bind_selected_scope_partition
from agentflow_core.app.endpoints.principal_guards import (
    require_scoped_machine_principal,
    require_tenant_admin_principal,
)
from agentflow_core.app.endpoints.request_context import set_request_tool_context
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user, security
from agentflow_core.error_codes import ErrorCode
from agentflow_core.extension_error_codes import ExtensionErrorCode, define_error_code
from agentflow_core.identity.principal import AuthenticatedPrincipal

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
