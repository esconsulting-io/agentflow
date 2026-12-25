"""Knowledge-base API errors, all rendered as the standard ``ApiError`` body.

The KB authorization functions (``authorization.py``) raise ``KnowledgeBaseNotFound`` and ``KnowledgeBaseAccessDenied``;
every KB route, the document viewer and the agent-assignment routes let them propagate unchanged.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import status

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_principal
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import PluginProviderUnavailableError
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseOwnerError


class KnowledgeBaseNotFound(ApiError):
    """The KB does not exist or the caller may not reach it; the response never says which."""

    def __init__(self, knowledge_base_id: str) -> None:
        super().__init__(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.KNOWLEDGE_BASE_NOT_FOUND,
            f"Knowledge base '{knowledge_base_id}' not found.",
            {"knowledge_base_id": knowledge_base_id},
        )
        self.knowledge_base_id = knowledge_base_id


class KnowledgeBaseAccessDenied(ApiError):
    """The caller's role, knowledge-base scope or agent assignment refuses the request."""

    def __init__(self, message: str) -> None:
        super().__init__(status.HTTP_403_FORBIDDEN, ErrorCode.PERMISSION_DENIED, message)


def knowledge_base_scope_write_error(exc: KnowledgeBaseOwnerError | PluginProviderUnavailableError) -> ApiError:
    if isinstance(exc, PluginProviderUnavailableError):
        return ApiError(
            503,
            ErrorCode.KNOWLEDGE_BASE_SCOPE_UNAVAILABLE,
            "Knowledge-base ownership validation is temporarily unavailable.",
        )
    return ApiError(400, ErrorCode.KNOWLEDGE_BASE_SCOPE_INVALID, "Knowledge-base ownership scope is unavailable.")


@contextmanager
def knowledge_base_scope_write_errors() -> Iterator[None]:
    """Keep provider diagnostics out of expected ownership rejection responses."""
    try:
        yield
    except (PluginProviderUnavailableError, KnowledgeBaseOwnerError) as exc:
        raise knowledge_base_scope_write_error(exc) from exc


async def require_knowledge_base_admin(current_user: AuthenticatedPrincipal, message: str) -> None:
    """Tenant admin (user or scoped machine principal), else ``KnowledgeBaseAccessDenied``."""
    if not await is_tenant_admin_principal(current_user, detail=message):
        raise KnowledgeBaseAccessDenied(message)
