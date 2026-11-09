"""``ApiError`` rendering for the knowledge-base catalog and assignment routes.

The KB authorization helpers (``helpers.py``) also serve the content routes, which still raise ``HTTPException``.
Catalog and assignment routes run those helpers inside ``knowledge_base_api_errors`` so their 403/404 outcomes reach
clients as ``permission_denied`` / ``knowledge_base_not_found`` with unchanged status codes.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException, status

from app.api_errors import ApiError
from app.endpoints.principal_guards import is_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal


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
