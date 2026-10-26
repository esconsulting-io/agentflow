"""Shared helpers for operation-backed batch endpoints."""

from __future__ import annotations

import uuid

from fastapi import HTTPException
import sqlalchemy.exc as sa_exc

from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.batch.job_store import JobMetadata, create_job, find_job_by_idempotency_key
from framework.batch.models import CompletionRequest, OperationJobResponse
from framework.batch.provider_batches import (
    ProviderBatchError,
    is_provider_batch_request,
    validate_provider_batch_request,
)

MAX_RESULTS_LIMIT = 10_000


async def submit_async_operation(
    request: CompletionRequest,
    current_user: AuthenticatedPrincipal,
    idempotency_key: str | None = None,
    retry_of_job_id: str | None = None,
    retry_item_indexes: list[int] | None = None,
) -> OperationJobResponse:
    tenant = current_user.tenant_name
    user_id = current_user.user_id
    if current_user.runtime_budget_context is None:
        raise HTTPException(status_code=503, detail="Budget context is unavailable for batch execution.")
    if is_provider_batch_request(request):
        try:
            await validate_provider_batch_request(request, tenant)
        except (ProviderBatchError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if idempotency_key:
        existing = await find_job_by_idempotency_key(
            user_id=user_id,
            tenant_id=tenant,
            idempotency_key=idempotency_key,
        )
        if existing:
            return OperationJobResponse(
                id=existing["id"],
                status=existing["status"],
                total_items=existing["total_items"],
            )

    job_id = str(uuid.uuid4())
    items_serialized = request.serialized_items()
    metadata = JobMetadata(
        operation=request.operation,
        config=request.serialized_config(),
        tenant_id=tenant,
        idempotency_key=idempotency_key,
        retry_of_job_id=retry_of_job_id,
        retry_item_indexes=retry_item_indexes,
        budget_context=current_user.runtime_budget_context.model_dump(mode="json", by_alias=True),
    )

    try:
        await create_job(
            job_id=job_id,
            user_id=user_id,
            items=items_serialized,
            metadata=metadata,
        )
    except sa_exc.IntegrityError:
        if idempotency_key:
            existing = await find_job_by_idempotency_key(
                user_id=user_id,
                tenant_id=tenant,
                idempotency_key=idempotency_key,
            )
            if existing:
                return OperationJobResponse(
                    id=existing["id"],
                    status=existing["status"],
                    total_items=existing["total_items"],
                )
        raise

    return OperationJobResponse(id=job_id, total_items=len(request.items))
