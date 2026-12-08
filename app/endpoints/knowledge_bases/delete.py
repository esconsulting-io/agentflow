from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request, Response, status
from pydantic import BaseModel
import sqlalchemy as sa

from app.api_errors import ApiError, api_error_responses
from app.authorization import RESOURCE_ACCESS, authorize
from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.authorization import KnowledgeBaseIdPath, get_authorized_kb_from_database
from app.endpoints.principal_guards import is_tenant_admin_principal
from app.endpoints.shared import invalidate_tenant_runtime_caches
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import get_database, require_resolved_tenant_name
from framework.database.migration_models import KnowledgeBaseDeletion, KnowledgeBaseStorageWrite
from framework.error_codes import ErrorCode
from framework.knowledge.kb_lifecycle import delete_kb_resources
from framework.services.agent_tool_requirements import RequiredToolError


@router.delete(
    "/{knowledge_base_id}",
    summary="Delete a knowledge base",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409),
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def delete_knowledge_base(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> Response:
    kb = await get_authorized_kb_from_database(
        str(knowledge_base_id), current_user, request=request, write=True, management=True
    )
    # ``delete_kb_resources`` already logs the per-step outcomes; no extra
    # endpoint-level log needed.
    try:
        result = await delete_kb_resources(kb, requested_by_user_id=current_user.user_id, wait_for_purge=False)
    except RequiredToolError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.KNOWLEDGE_BASE_REQUIRED_TOOL_CONFLICT, str(exc)) from exc
    # The deletion dropped ``agent_knowledge_bases`` rows for every agent, so
    # cached agent trees across the tenant must be rebuilt.
    await invalidate_tenant_runtime_caches(tools=True, operation="knowledge base deletion")
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers={"X-KB-Deletion-ID": result.deletion_id})


class KBDeletionStatus(BaseModel):
    deletion_id: UUID
    knowledge_base_id: UUID
    created_at: datetime
    completed_at: datetime | None
    attempts: int
    pending_storage_operations: int
    last_error_code: str | None


@router.get("/deletions/{deletion_id}", response_model=KBDeletionStatus, responses=api_error_responses(404))
async def get_knowledge_base_deletion(
    deletion_id: UUID,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> KBDeletionStatus:
    if current_user.tenant_name != require_resolved_tenant_name():
        raise ApiError(
            status.HTTP_403_FORBIDDEN, ErrorCode.TENANT_CONTEXT_MISMATCH, "Tenant context differs from principal"
        )
    db = await get_database()
    async with db.async_session_factory() as session:
        receipt = await session.get(KnowledgeBaseDeletion, deletion_id)
        if receipt is None:
            raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.KB_DELETION_NOT_FOUND, "KB deletion was not found")
        is_owner = receipt.requested_by_user_id is not None and receipt.requested_by_user_id == current_user.user_id
        if not is_owner and not await is_tenant_admin_principal(current_user, detail="Tenant admin scope required"):
            raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.KB_DELETION_NOT_FOUND, "KB deletion was not found")
        pending = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(KnowledgeBaseStorageWrite)
                .where(KnowledgeBaseStorageWrite.kb_id == receipt.kb_id)
            )
        ).scalar_one()
        return KBDeletionStatus(
            deletion_id=receipt.id,
            knowledge_base_id=receipt.kb_id,
            created_at=receipt.created_at,
            completed_at=receipt.completed_at,
            attempts=receipt.attempts,
            pending_storage_operations=pending,
            last_error_code=receipt.last_error_code,
        )
