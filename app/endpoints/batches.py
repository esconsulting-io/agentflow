# pyright: reportArgumentType=false
"""
Batch job management endpoints
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Response, UploadFile

from app.endpoints.batch_helpers import MAX_RESULTS_LIMIT, submit_async_operation
from app.endpoints.files import submit_uploaded_batch_file
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.batch.job_store import (
    ASYNC_JOB_TERMINAL_STATUSES,
    count_results,
    delete_job,
    get_failed_items,
    get_results,
    get_status,
    list_jobs,
    mark_cancelled,
    parse_metadata_dict,
)
from framework.batch.models import (
    CompletionRequest,
    JobListResponse,
    JobResultsResponse,
    JobStatusResponse,
    OperationJobResponse,
)
from framework.batch.provider_batches import ProviderBatchError, cancel_provider_batch
from framework.cancellation import cancel_call
from framework.logging.enhanced_logger import get_logger
from framework.utils.sse import create_sse_response, release_sse_slot, sse_slot_or_503, try_acquire_sse_slot

router = APIRouter(
    prefix="/batches",
    tags=["batches"],
)
logger = get_logger()

BATCH_STREAM_DEFAULT_POLL_INTERVAL_SECONDS = 1.0
BATCH_STREAM_TERMINAL_STATUSES = ASYNC_JOB_TERMINAL_STATUSES


def _require_batch_owner(job: dict, current_user: Auth0User) -> None:
    """Require matching owner and reject cross-tenant rows when tenant metadata is present."""
    if job.get("created_by_user_id") != current_user.auth0_user_id:
        raise HTTPException(status_code=404, detail="Job not found")
    metadata = parse_metadata_dict(job.get("metadata"))
    tenant_id = metadata.get("tenant_id") if metadata else None
    if tenant_id is None:
        return
    if tenant_id != current_user.tenant_name:
        raise HTTPException(status_code=404, detail="Job not found")


def _public_metadata(metadata: object) -> dict[str, object] | None:
    metadata_dict = parse_metadata_dict(metadata)
    if metadata_dict is None:
        return None

    public = dict(metadata_dict)
    public.pop("processing_lease_at", None)
    public.pop("webhook_secret", None)
    config = public.get("config")
    if isinstance(config, dict):
        public_config = dict(config)
        public_config.pop("webhook_secret", None)
        public_config.pop("managed_by", None)
        public["config"] = public_config
    return public


def _to_status_response(job: dict) -> JobStatusResponse:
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
        metadata=_public_metadata(job.get("metadata")),
    )


def _csv_cell(value: object) -> object:
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True)
    return value


def _records_to_csv(results: list[dict[str, object]]) -> str:
    if not results:
        return ""
    fieldnames = sorted({key for row in results for key in row})
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in results:
        writer.writerow({key: _csv_cell(value) for key, value in row.items()})
    return buffer.getvalue()


@router.post("", response_model=OperationJobResponse)
async def create_batch(
    request: CompletionRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: Auth0User = Depends(get_current_user),
) -> OperationJobResponse:
    """Submit a batch job for processing."""
    return await submit_async_operation(request, current_user, idempotency_key=idempotency_key)


@router.post("/upload", response_model=OperationJobResponse)
async def upload_batch_file(
    file: UploadFile = File(...),
    operation: str | None = Form(default=None),
    categories: str | None = Form(default=None),
    multi_label: bool = Form(default=False),
    summary_instructions: str | None = Form(default=None),
    extraction_instructions: str | None = Form(default=None),
    fields: str | None = Form(default=None),
    runtime_categories: str | None = Form(default=None),
    include_context: bool | None = Form(default=None),
    system_prompt: str | None = Form(default=None),
    user_prompt_template: str | None = Form(default=None),
    template: str | None = Form(default=None),
    response_format: str | None = Form(default=None),
    model: str | None = Form(default=None),
    temperature: float | None = Form(default=None),
    max_tokens: int | None = Form(default=None),
    max_concurrent: int | None = Form(default=None),
    webhook_url: str | None = Form(default=None),
    webhook_secret: str | None = Form(default=None),
    current_user: Auth0User = Depends(get_current_user),
) -> OperationJobResponse:
    """Upload a multipart file for batch processing.

    This aliases the canonical `/files` endpoint for SDKs that expose batch-file
    upload as a member of the batches resource.
    """
    return await submit_uploaded_batch_file(
        file=file,
        operation=operation,
        categories=categories,
        multi_label=multi_label,
        summary_instructions=summary_instructions,
        extraction_instructions=extraction_instructions,
        fields=fields,
        runtime_categories=runtime_categories,
        include_context=include_context,
        system_prompt=system_prompt,
        user_prompt_template=user_prompt_template,
        template=template,
        response_format=response_format,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        max_concurrent=max_concurrent,
        webhook_url=webhook_url,
        webhook_secret=webhook_secret,
        current_user=current_user,
    )


@router.get("", response_model=JobListResponse)
async def list_batches(
    status: str | None = None,
    operation: str | None = None,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=MAX_RESULTS_LIMIT),
    current_user: Auth0User = Depends(get_current_user),
) -> JobListResponse:
    """List batch jobs owned by the authenticated user."""
    # `CompletionRequest.normalize_operation` rewrites `"classify"` → `"label"`
    # before persistence, so jobs land in the store under the canonical name.
    # The filter must apply the same normalization or `?operation=classify`
    # would query `metadata->>'operation' = 'classify'` and match nothing.
    normalized_operation = "label" if operation == "classify" else operation
    jobs, total = await list_jobs(
        user_id=current_user.auth0_user_id,
        tenant_id=current_user.tenant_name,
        status=status,
        operation=normalized_operation,
        offset=offset,
        limit=limit,
    )
    # Cursor advances by the actual rows returned, not the requested limit:
    # concurrent deletions can produce a short page even when more rows exist
    # past the count, and bumping by `limit` would skip the gap. The extra
    # `len(jobs) > 0` guard handles the racier corner case where the COUNT
    # query saw more rows than the paginated query returned (e.g. a delete
    # landed in between the two reads); without it `cursor == offset` and
    # `next_offset == offset` traps clients in an infinite paging loop.
    cursor = offset + len(jobs)
    next_offset = cursor if cursor < total and len(jobs) > 0 else None
    return JobListResponse(
        jobs=[_to_status_response(job) for job in jobs],
        total=total,
        offset=offset,
        limit=limit,
        has_more=next_offset is not None,
        next_offset=next_offset,
    )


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

    return _to_status_response(job)


async def _batch_status_events(batch_id: str, *, current_user: Auth0User, poll_interval: float):
    last_signature: tuple[str, int, int, str | None, str | None] | None = None
    while True:
        job = await get_status(batch_id)
        if not job:
            yield {
                "type": "batch.status",
                "job": None,
                "status": "missing",
                "message": "Job not found",
            }
            return

        try:
            _require_batch_owner(job, current_user)
        except HTTPException:
            yield {
                "type": "batch.status",
                "job": None,
                "status": "missing",
                "message": "Job not found",
            }
            return

        signature = (
            str(job.get("status") or ""),
            int(job.get("processed_items") or 0),
            int(job.get("total_items") or 0),
            job.get("completed_at").isoformat() if job.get("completed_at") else None,
            str(job.get("error") or "") or None,
        )
        if signature != last_signature:
            response = _to_status_response(job)
            yield {
                "type": "batch.status",
                "job": response.model_dump(),
                "status": response.status,
            }
            last_signature = signature

        if str(job.get("status") or "") in BATCH_STREAM_TERMINAL_STATUSES:
            return
        await asyncio.sleep(poll_interval)


@router.get("/{batch_id}/stream")
async def stream_batch_status(
    batch_id: str,
    poll_interval: float = Query(
        BATCH_STREAM_DEFAULT_POLL_INTERVAL_SECONDS,
        ge=0.2,
        le=5.0,
        description="Seconds between durable job status checks",
    ),
    current_user: Auth0User = Depends(get_current_user),
):
    """Stream durable batch/background job status until it reaches a terminal state."""
    job = await get_status(batch_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _require_batch_owner(job, current_user)

    async with sse_slot_or_503(
        tenant_id=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
        acquire=try_acquire_sse_slot,
        release=release_sse_slot,
    ) as sse_lease:
        response = create_sse_response(
            _batch_status_events(batch_id, current_user=current_user, poll_interval=poll_interval),
            cancel_on_disconnect=False,
            release_sse_slot_on_close=True,
        )
        sse_lease.handed_off = True
        return response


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
    format: Literal["json", "jsonl", "csv"] = Query("json"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=1000, ge=1, le=MAX_RESULTS_LIMIT),
    current_user: Auth0User = Depends(get_current_user),
) -> JobResultsResponse | Response:
    """Get batch job results."""
    job = await get_status(batch_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _require_batch_owner(job, current_user)

    results = await get_results(batch_id, offset=offset, limit=limit)
    total = await count_results(batch_id)
    # See `list_batches` — same `len(results) > 0` guard handles the rare
    # COUNT-vs-page race that would otherwise loop the client.
    cursor = offset + len(results)
    next_offset = cursor if cursor < total and len(results) > 0 else None

    if format == "json":
        return JobResultsResponse(
            id=batch_id,
            status=job["status"],
            offset=offset,
            limit=limit,
            total=total,
            has_more=next_offset is not None,
            next_offset=next_offset,
            results=results,
        )

    if format == "jsonl":
        lines = "\n".join(json.dumps(record) for record in results)
        return Response(content=lines, media_type="application/x-ndjson")

    return Response(content=_records_to_csv(results), media_type="text/csv")


@router.post("/{batch_id}/cancel")
async def cancel_batch(
    batch_id: str,
    current_user: Auth0User = Depends(get_current_user),
) -> dict[str, object]:
    """Request cancellation for a queued, processing, or submitted batch job."""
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

    metadata_dict = parse_metadata_dict(job.get("metadata"))
    provider_metadata = metadata_dict.get("provider_batch") if isinstance(metadata_dict, dict) else None
    if current_status == "submitted" and isinstance(provider_metadata, dict):
        try:
            await cancel_provider_batch(provider_metadata=provider_metadata, tenant_id=current_user.tenant_name)
        except ProviderBatchError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception as exc:
            logger.error(
                "Provider batch cancellation failed",
                exc_info=True,
                extra={"batch_id": batch_id, "user_id": current_user.auth0_user_id, "error": str(exc)},
            )
            raise HTTPException(status_code=502, detail="Provider batch cancellation failed") from exc

    await cancel_call(
        f"batch_{batch_id}",
        tenant=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )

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


@router.post("/{batch_id}/retry-failed", response_model=OperationJobResponse)
async def retry_failed_batch_items(
    batch_id: str,
    current_user: Auth0User = Depends(get_current_user),
) -> OperationJobResponse:
    """Create a new batch containing only failed items from a previous batch."""
    job = await get_status(batch_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _require_batch_owner(job, current_user)

    metadata = parse_metadata_dict(job.get("metadata"))
    config = metadata.get("config") if isinstance(metadata, dict) else None
    if not isinstance(config, dict):
        raise HTTPException(status_code=409, detail="Batch job cannot be retried because its request config is missing")

    failed_items = await get_failed_items(batch_id)
    if not failed_items:
        raise HTTPException(status_code=409, detail="Batch job has no failed items to retry")

    try:
        retry_request = CompletionRequest(
            **config,
            items=[item.data for item in failed_items],
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=f"Batch job cannot be retried: {exc}") from exc

    return await submit_async_operation(
        retry_request,
        current_user,
        retry_of_job_id=batch_id,
        retry_item_indexes=[item.index for item in failed_items],
    )


@router.delete("/{batch_id}", status_code=204)
async def delete_batch(
    batch_id: str,
    current_user: Auth0User = Depends(get_current_user),
) -> Response:
    """Delete a completed batch job and its stored results."""
    job = await get_status(batch_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _require_batch_owner(job, current_user)
    if str(job.get("status") or "") in {"queued", "processing", "submitted"}:
        raise HTTPException(status_code=409, detail="Cancel the batch before deleting it")
    deleted = await delete_job(batch_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Job not found")
    return Response(status_code=204)
