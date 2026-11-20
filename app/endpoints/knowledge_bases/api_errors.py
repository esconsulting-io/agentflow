"""Knowledge-base authorization errors and their ``ApiError`` rendering for the catalog and assignment routes.

The KB authorization helpers (``helpers.py``) raise ``KnowledgeBaseNotFound`` and ``KnowledgeBaseAccessDenied``. They
are ``HTTPException``s, so content routes answer with their status and ``detail``. Catalog and assignment routes run the
helpers inside ``knowledge_base_api_errors`` so their 403/404 outcomes reach clients as ``permission_denied`` /
``knowledge_base_not_found`` with unchanged status codes.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException, status

from app.api_errors import ApiError
from app.endpoints.principal_guards import is_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.knowledge.scope_policy import KnowledgeBaseOwnerError
from framework.plugins.contracts import PluginProviderUnavailableError


class KnowledgeBaseNotFound(HTTPException):
    """The KB does not exist or the caller may not reach it; the response never says which."""

    def __init__(self, knowledge_base_id: str) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Knowledge base '{knowledge_base_id}' not found"
        )
        self.knowledge_base_id = knowledge_base_id


class KnowledgeBaseAccessDenied(HTTPException):
    """The caller's knowledge-base scope or agent assignment refuses the request."""

    def __init__(self, message: str) -> None:
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=message)


def knowledge_base_scope_write_error(exc: KnowledgeBaseOwnerError | PluginProviderUnavailableError) -> ApiError:
    if isinstance(exc, PluginProviderUnavailableError):
        return ApiError(
            503, "knowledge_base_scope_unavailable", "Knowledge-base ownership validation is temporarily unavailable."
        )
    return ApiError(400, "knowledge_base_scope_invalid", "Knowledge-base ownership scope is unavailable.")


@contextmanager
def knowledge_base_scope_write_errors() -> Iterator[None]:
    """Keep provider diagnostics out of expected ownership rejection responses."""
    try:
        yield
    except (PluginProviderUnavailableError, KnowledgeBaseOwnerError) as exc:
        raise knowledge_base_scope_write_error(exc) from exc


def knowledge_base_not_found(knowledge_base_id: str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        "knowledge_base_not_found",
        f"Knowledge base '{knowledge_base_id}' not found.",
        {"knowledge_base_id": knowledge_base_id},
    )


def permission_denied(message: str) -> ApiError:
    return ApiError(status.HTTP_403_FORBIDDEN, "permission_denied", message)


@contextmanager
def knowledge_base_api_errors(knowledge_base_id: str | None = None) -> Iterator[None]:
    """Render helper 403s, and 404s for ``knowledge_base_id``, as ``ApiError``s."""
    try:
        yield
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND and knowledge_base_id is not None:
            raise knowledge_base_not_found(knowledge_base_id) from exc
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            raise permission_denied(str(exc.detail)) from exc
        raise


async def require_knowledge_base_admin(current_user: AuthenticatedPrincipal, message: str) -> None:
    """Tenant admin (user or scoped machine principal), else ``permission_denied``."""
    if not await is_tenant_admin_principal(current_user, detail=message):
        raise permission_denied(message)
