"""Tenant-admin control plane for durable knowledge-base creation."""

from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status

from app.endpoints.knowledge_bases.idempotency import require_idempotency_key
from app.endpoints.knowledge_bases.response_models import (
    KnowledgeBaseCreationActionRequest,
    KnowledgeBaseCreationOperationListResponse,
    KnowledgeBaseCreationOperationResponse,
)
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.knowledge.creation import (
    CreationConflictError,
    CreationNotFoundError,
    cancel_operation,
    creation_operations_enabled,
    dismiss_operation,
    get_operation,
    list_operations,
    retry_operation,
)

router = APIRouter(prefix="/knowledge-base-operations", tags=["knowledge-base-operations"])


async def _require_admin(current_user: AuthenticatedPrincipal = Depends(get_current_user)) -> AuthenticatedPrincipal:
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for knowledge-base creation operations."
    )
    if not creation_operations_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")
    return current_user


def _map_error(exc: Exception) -> HTTPException:
    if isinstance(exc, CreationNotFoundError):
        return HTTPException(status_code=404, detail="Knowledge-base creation operation was not found")
    if isinstance(exc, CreationConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=500, detail="Knowledge-base creation operation failed")


@router.get("", response_model=KnowledgeBaseCreationOperationListResponse, response_model_exclude_none=True)
async def list_creation_operations(
    current_user: AuthenticatedPrincipal = Depends(_require_admin),
    cursor: datetime | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
):
    items, next_cursor = await list_operations(current_user.tenant_name, cursor=cursor, limit=limit)
    return {"items": items, "next_cursor": next_cursor}


@router.get("/{operation_id}", response_model=KnowledgeBaseCreationOperationResponse, response_model_exclude_none=True)
async def get_creation_operation(
    operation_id: str,
    current_user: AuthenticatedPrincipal = Depends(_require_admin),
):
    try:
        return await get_operation(operation_id, current_user.tenant_name)
    except (CreationConflictError, CreationNotFoundError) as exc:
        raise _map_error(exc) from exc


@router.post(
    "/{operation_id}/cancel", response_model=KnowledgeBaseCreationOperationResponse, response_model_exclude_none=True
)
async def cancel_creation_operation(
    operation_id: str,
    request: KnowledgeBaseCreationActionRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_admin),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    action_key = require_idempotency_key(idempotency_key)
    try:
        return await cancel_operation(
            operation_id, current_user.tenant_name, current_user.user_id, request.expected_version, action_key
        )
    except (CreationConflictError, CreationNotFoundError) as exc:
        raise _map_error(exc) from exc


@router.post(
    "/{operation_id}/retry", response_model=KnowledgeBaseCreationOperationResponse, response_model_exclude_none=True
)
async def retry_creation_operation(
    operation_id: str,
    request: KnowledgeBaseCreationActionRequest,
    response: Response,
    current_user: AuthenticatedPrincipal = Depends(_require_admin),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    action_key = require_idempotency_key(idempotency_key)
    try:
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
    request: KnowledgeBaseCreationActionRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_admin),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    action_key = require_idempotency_key(idempotency_key)
    try:
        return await dismiss_operation(
            operation_id, current_user.tenant_name, current_user.user_id, request.expected_version, action_key
        )
    except (CreationConflictError, CreationNotFoundError) as exc:
        raise _map_error(exc) from exc
