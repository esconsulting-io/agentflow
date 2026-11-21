"""Creator-or-admin control plane for durable knowledge-base creation.

Any authenticated user may create knowledge bases; each operation is visible
and actionable to its creator, while tenant admins keep full tenant-wide
access. Non-creators are denied as 404 so operation existence is not leaked.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status

from app.api_errors import api_error_responses
from app.endpoints.knowledge_bases.api_errors import knowledge_base_scope_write_errors
from app.endpoints.knowledge_bases.authorization import knowledge_base_owner_scope_path
from app.endpoints.knowledge_bases.idempotency import require_idempotency_key
from app.endpoints.knowledge_bases.response_models import (
    KnowledgeBaseCreationActionRequest,
    KnowledgeBaseCreationOperationListResponse,
    KnowledgeBaseCreationOperationResponse,
)
from app.endpoints.principal_guards import is_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.knowledge.creation import (
    CreationConflictError,
    CreationNotFoundError,
    cancel_operation,
    creation_operations_enabled,
    dismiss_operation,
    get_operation,
    get_operation_binding_targets,
    get_operation_owner_id,
    list_operations,
    retry_operation,
)

router = APIRouter(prefix="/knowledge-base-operations", tags=["knowledge-base-operations"])

_ADMIN_CHECK_DETAIL = "Tenant admin permission required for knowledge-base creation operations."


async def _require_operations_principal(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> AuthenticatedPrincipal:
    if not creation_operations_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")
    return current_user


def _target_matches_selected_scope(target: dict[str, str] | None, selected_scope_path) -> bool:
    if selected_scope_path is None:
        return target is None
    if target is None:
        return False
    leaf = selected_scope_path[-1]
    return target == {"provider": leaf.provider, "scope_type": leaf.scope_type, "scope_id": leaf.scope_id}


async def _require_operation_access(
    operation_id: str,
    current_user: AuthenticatedPrincipal,
    http_request: Request,
) -> None:
    """Allow the operation's creator or a tenant admin; deny non-creators as 404 (no existence leak)."""
    selected_scope_path = await knowledge_base_owner_scope_path(http_request, current_user)
    if not await is_tenant_admin_principal(current_user, detail=_ADMIN_CHECK_DETAIL):
        try:
            owner_id = await get_operation_owner_id(operation_id, current_user.tenant_name)
        except CreationNotFoundError as exc:
            raise _map_error(exc) from exc
        if owner_id != current_user.user_id:
            raise _map_error(CreationNotFoundError())
    targets = await get_operation_binding_targets([operation_id], current_user.tenant_name)
    if not _target_matches_selected_scope(targets.get(operation_id), selected_scope_path):
        raise _map_error(CreationNotFoundError())


def _map_error(exc: Exception) -> HTTPException:
    if isinstance(exc, CreationNotFoundError):
        return HTTPException(status_code=404, detail="Knowledge-base creation operation was not found")
    if isinstance(exc, CreationConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=500, detail="Knowledge-base creation operation failed")


@router.get("", response_model=KnowledgeBaseCreationOperationListResponse, response_model_exclude_none=True)
async def list_creation_operations(
    http_request: Request,
    current_user: AuthenticatedPrincipal = Depends(_require_operations_principal),
    cursor: datetime | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
):
    is_admin = await is_tenant_admin_principal(current_user, detail=_ADMIN_CHECK_DETAIL)
    selected_scope_path = await knowledge_base_owner_scope_path(http_request, current_user)
    owner_scope = None
    if selected_scope_path is not None:
        leaf = selected_scope_path[-1]
        owner_scope = (leaf.provider, leaf.scope_type, leaf.scope_id)
    items, next_cursor = await list_operations(
        current_user.tenant_name,
        cursor=cursor,
        limit=limit,
        created_by_user_id=None if is_admin else current_user.user_id,
        owner_scope=owner_scope,
        enforce_owner_scope=True,
    )
    return {"items": items, "next_cursor": next_cursor}


@router.get("/{operation_id}", response_model=KnowledgeBaseCreationOperationResponse, response_model_exclude_none=True)
async def get_creation_operation(
    http_request: Request,
    operation_id: str,
    current_user: AuthenticatedPrincipal = Depends(_require_operations_principal),
):
    await _require_operation_access(operation_id, current_user, http_request)
    try:
        return await get_operation(operation_id, current_user.tenant_name)
    except (CreationConflictError, CreationNotFoundError) as exc:
        raise _map_error(exc) from exc


@router.post(
    "/{operation_id}/cancel", response_model=KnowledgeBaseCreationOperationResponse, response_model_exclude_none=True
)
async def cancel_creation_operation(
    operation_id: str,
    http_request: Request,
    request: KnowledgeBaseCreationActionRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_operations_principal),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    await _require_operation_access(operation_id, current_user, http_request)
    action_key = require_idempotency_key(idempotency_key)
    try:
        return await cancel_operation(
            operation_id, current_user.tenant_name, current_user.user_id, request.expected_version, action_key
        )
    except (CreationConflictError, CreationNotFoundError) as exc:
        raise _map_error(exc) from exc


@router.post(
    "/{operation_id}/retry",
    response_model=KnowledgeBaseCreationOperationResponse,
    response_model_exclude_none=True,
    responses=api_error_responses(400, 503),
)
async def retry_creation_operation(
    operation_id: str,
    http_request: Request,
    request: KnowledgeBaseCreationActionRequest,
    response: Response,
    current_user: AuthenticatedPrincipal = Depends(_require_operations_principal),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    await _require_operation_access(operation_id, current_user, http_request)
    action_key = require_idempotency_key(idempotency_key)
    try:
        with knowledge_base_scope_write_errors():
            operation = await retry_operation(
                operation_id, current_user.tenant_name, current_user.user_id, request.expected_version, action_key
            )
    except (CreationConflictError, CreationNotFoundError) as exc:
        raise _map_error(exc) from exc
    response.status_code = status.HTTP_202_ACCEPTED
    return operation


@router.post(
    "/{operation_id}/dismiss", response_model=KnowledgeBaseCreationOperationResponse, response_model_exclude_none=True
)
async def dismiss_creation_operation(
    operation_id: str,
    http_request: Request,
    request: KnowledgeBaseCreationActionRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_operations_principal),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    await _require_operation_access(operation_id, current_user, http_request)
    action_key = require_idempotency_key(idempotency_key)
    try:
        return await dismiss_operation(
            operation_id, current_user.tenant_name, current_user.user_id, request.expected_version, action_key
        )
    except (CreationConflictError, CreationNotFoundError) as exc:
        raise _map_error(exc) from exc
