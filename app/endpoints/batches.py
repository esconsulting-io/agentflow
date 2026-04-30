# pyright: reportArgumentType=false
"""
Batch job management endpoints
"""

from __future__ import annotations

import csv
import io
import json

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response

from app.endpoints.completions import MAX_RESULTS_LIMIT, submit_async_operation
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.batch.job_store import get_results, get_status, mark_cancelled
from framework.batch.models import CompletionRequest, JobResultsResponse, JobStatusResponse, OperationJobResponse
from framework.cancellation import cancel_call
from framework.logging.enhanced_logger import get_logger

router = APIRouter(
    prefix="/batches",
    tags=["batches"],
)
logger = get_logger()

BATCH_OUTPUT_FORMATS = ("json", "jsonl", "csv")


def _require_batch_owner(job: dict, current_user: Auth0User) -> None:
    """Fail closed unless the batch row belongs to the authenticated user."""
    if job.get("created_by_user_id") != current_user.auth0_user_id:
        raise HTTPException(status_code=404, detail="Job not found")


@router.post("", response_model=OperationJobResponse)
async def create_batch(
    request: CompletionRequest,
    background_tasks: BackgroundTasks,
    current_user: Auth0User = Depends(get_current_user),
) -> OperationJobResponse:
    """Submit a batch job for processing."""
    return await submit_async_operation(request, background_tasks, current_user)


@router.get("/{batch_id}", response_model=JobStatusResponse)
async def get_batch_status(
    batch_id: str,
    current_user: Auth0User = Depends(get_current_user),
) -> JobStatusResponse:
    """Get batch job status."""
    job = await get_status(batch_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _require_batch_owner(job, current_user)

    metadata = job.get("metadata")
    metadata_dict = json.loads(metadata) if isinstance(metadata, str) and metadata else metadata

    return JobStatusResponse(
        id=job["id"],
        status=job["status"],
        progress={
            "processed": job["processed_items"],
            "total": job["total_items"],
            "percent": (job["processed_items"] / job["total_items"] * 100) if job["total_items"] else 0,
        },
        created_by_user_id=job.get("created_by_user_id"),
        created_at=job["created_at"].isoformat() if job.get("created_at") else None,
        started_at=job["started_at"].isoformat() if job.get("started_at") else None,
        completed_at=job["completed_at"].isoformat() if job.get("completed_at") else None,
        error=job.get("error"),
        metadata=metadata_dict,
    )


@router.get(
    "/{batch_id}/output",
    response_model=JobResultsResponse,
    responses={
        200: {
            "description": "Batch output. Use format=json for paginated JSON, jsonl for NDJSON, or csv for CSV.",
            "content": {
                "application/x-ndjson": {"schema": {"type": "string"}},
                "text/csv": {"schema": {"type": "string"}},
            },
        },
        400: {"description": "Unsupported output format"},
    },
)
async def get_batch_output(
    batch_id: str,
    format: str = Query("json", json_schema_extra={"enum": BATCH_OUTPUT_FORMATS}),
    offset: int = 0,
    limit: int = 1000,
    current_user: Auth0User = Depends(get_current_user),
) -> JobResultsResponse | Response:
    """Get batch job results."""
    if limit > MAX_RESULTS_LIMIT:
        limit = MAX_RESULTS_LIMIT

    job = await get_status(batch_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _require_batch_owner(job, current_user)

    results = await get_results(batch_id, offset=offset, limit=limit)

    if format == "json":
        return JobResultsResponse(
            id=batch_id,
            status=job["status"],
            offset=offset,
            limit=limit,
            results=results,
        )

    if format == "jsonl":
        lines = "\n".join(json.dumps(record) for record in results)
        return Response(content=lines, media_type="application/x-ndjson")

    if format == "csv":
        if not results:
            csv_data = ""
        else:
            buffer = io.StringIO()
            writer = csv.DictWriter(buffer, fieldnames=list(results[0].keys()))
            writer.writeheader()
            writer.writerows(results)
            csv_data = buffer.getvalue()
        return Response(content=csv_data, media_type="text/csv")

    raise HTTPException(status_code=400, detail="Unsupported format")


@router.post("/{batch_id}/cancel")
async def cancel_batch(
    batch_id: str,
    current_user: Auth0User = Depends(get_current_user),
) -> dict[str, object]:
    """Request cancellation for a queued or processing batch job."""
    job = await get_status(batch_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    # Only the batch submitter can cancel. Fail-closed: if the job has no
    # `created_by_user_id` recorded (legacy row, script-created, or a code
    # path that didn't populate the field), reject rather than admit.
    _require_batch_owner(job, current_user)

    current_status = str(job.get("status") or "")
    if current_status == "cancelled":
        return {
            "success": True,
            "id": batch_id,
            "status": "cancelled",
            "message": "Batch job already cancelled",
        }
    if current_status in {"completed", "failed"}:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot cancel batch job in terminal state '{current_status}'",
        )

    await cancel_call(
        f"batch_{batch_id}",
        tenant=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )

    metadata = job.get("metadata")
    metadata_dict = json.loads(metadata) if isinstance(metadata, str) and metadata else metadata
    tool_call_id = None
    if isinstance(metadata_dict, dict):
        config = metadata_dict.get("config")
        if isinstance(config, dict):
            tool_call_id = config.get("tool_call_id")
    if isinstance(tool_call_id, str) and tool_call_id:
        await cancel_call(
            tool_call_id,
            tenant=current_user.tenant_name,
            user_id=current_user.auth0_user_id,
        )

    cancelled = await mark_cancelled(batch_id, "Operation cancelled by user request")
    if not cancelled:
        # A concurrent worker transition can make this non-cancellable between reads.
        fresh = await get_status(batch_id)
        raise HTTPException(
            status_code=409,
            detail=f"Cannot cancel batch job in state '{fresh.get('status') if fresh else 'unknown'}'",
        )

    logger.info(
        "Batch cancellation requested",
        extra={"batch_id": batch_id, "user_id": current_user.auth0_user_id},
    )
    return {
        "success": True,
        "id": batch_id,
        "status": "cancelled",
        "message": "Batch cancellation requested",
    }
