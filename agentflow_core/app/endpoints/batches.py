# pyright: reportArgumentType=false
"""
Batch job management endpoints
"""

from __future__ import annotations

import asyncio
import csv
from datetime import datetime, timezone
import io
import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import CALLER_OWNED, authorize
from agentflow_core.app.endpoints.batch_helpers import MAX_RESULTS_LIMIT, submit_async_operation
from agentflow_core.app.endpoints.files import UPLOAD_FORMATS_DESCRIPTION, submit_uploaded_batch_file
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_next_offset, legacy_offset
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.app.sse_admission import acquire_sse_slot_or_503
from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_listing import JobListPosition, list_jobs
from agentflow_core.batch.job_store import (
    ASYNC_JOB_TERMINAL_STATUSES,
    BatchJobDeletionConflict,
    count_kb_ingest_outcomes,
    count_kb_reindex_outcomes,
    count_results,
    delete_job,
    get_failed_items,
    get_results,
    get_status,
    public_async_job_status,
)
from agentflow_core.batch.models import (
    CompletionRequest,
    JobListResponse,
    JobResultsResponse,
    JobStatusResponse,
    OperationJobResponse,
)
from agentflow_core.batch.provider_batches import (
    ProviderBatchError,
    cancel_provider_batch,
    captured_provider_batch_credentials,
)
from agentflow_core.cancellation import cancel_call
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.listing_cursor import (
    decode_keyset_cursor,
    decode_timestamp_cursor,
    encode_keyset_cursor,
    encode_timestamp_cursor,
    listing_context,
)
from agentflow_core.models.legacy_paging import DeprecatedNextOffset, DeprecatedOffset
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data, redact_text
from agentflow_core.streaming.response import SSE_RESPONSE, create_sse_response

router = APIRouter(
    prefix="/batches",
    tags=["batches"],
)
logger = get_logger()

BATCH_STREAM_DEFAULT_POLL_INTERVAL_SECONDS = 1.0
BATCH_STREAM_TERMINAL_STATUSES = ASYNC_JOB_TERMINAL_STATUSES
BACKGROUND_SUB_AGENT_STALE_AFTER_SECONDS = 900


class BackgroundSubAgentTaskBlocker(BaseModel):
    """Current attention item blocking a background sub-agent task."""

    kind: Literal["approval", "parent_reply"]
    marker_id: str
    source_id: str | None = None
    call_id: str | None = None
    parent_call_id: str | None = None
    root_call_id: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class BackgroundSubAgentTaskProjection(BaseModel):
    """First-class product projection for a durable background sub-agent task."""

    task_id: str = Field(..., description="Durable background task id")
    kind: Literal["background_sub_agent"] = "background_sub_agent"
    status: str = Field(..., description="Public task status")
    raw_status: str = Field(..., description="Persisted batch job status")
    blocked_on: BackgroundSubAgentTaskBlocker | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    display_name: str | None = None
    display_icon: str | None = None
    display_icon_color: str | None = None
    conversation_id: str | None = None
    message_id: str | None = None
    agent_id: str | None = None
    parent_call_id: str | None = None
    root_call_id: str | None = None
    created_by_user_id: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    last_activity_at: str | None = None
    heartbeat_age_seconds: int | None = None
    stale: bool = False
    error: str | None = None


class BackgroundSubAgentTaskListResponse(BaseModel):
    tasks: list[BackgroundSubAgentTaskProjection]
    total: int
    offset: DeprecatedOffset = 0
    limit: int
    has_more: bool
    next_offset: DeprecatedNextOffset = None
    next_cursor: str | None = None


_JOB_ORDER_FIELD = "created_at"
_RESULT_ORDER = "item_index:asc"


def _job_list_context(current_user: AuthenticatedPrincipal, **filters: object) -> str:
    return listing_context(
        listing="batch_jobs", tenant=current_user.tenant_name, caller=current_user.user_id, **filters
    )


def _decode_job_cursor(cursor: str | None, *, context: str) -> JobListPosition | None:
    if cursor is None:
        return None
    try:
        created_at, job_id = decode_timestamp_cursor(cursor, context=context, field=_JOB_ORDER_FIELD)
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, "Invalid or mismatched cursor.") from exc
    return JobListPosition(created_at=created_at.replace(tzinfo=timezone.utc), id=job_id)


def _job_page(jobs: list[dict[str, Any]], *, limit: int, context: str) -> tuple[list[dict[str, Any]], str | None]:
    """Trim the look-ahead row; the last returned job is the next page's keyset position."""
    if len(jobs) <= limit:
        return jobs, None
    page = jobs[:limit]
    last = page[-1]
    return page, encode_timestamp_cursor(last["created_at"], str(last["id"]), context=context, field=_JOB_ORDER_FIELD)


def _require_batch_owner(job: dict, current_user: AuthenticatedPrincipal) -> None:
    """Require the matching owner; the job was read from the caller's own tenant database."""
    if job.get("created_by_user_id") != current_user.user_id:
        raise ApiError(404, ErrorCode.BATCH_JOB_NOT_FOUND, "Job not found")


def _public_metadata(metadata: object) -> dict[str, object] | None:
    metadata_dict = parse_metadata_dict(metadata)
    if metadata_dict is None:
        return None

    public = dict(metadata_dict)
    public.pop("_writer_intents", None)
    public.pop("webhook_secret", None)
    public.pop("knowledge_base_scope", None)
    public.pop("budget_context", None)
    config = public.get("config")
    if isinstance(config, dict):
        public_config = dict(config)
        public_config.pop("webhook_secret", None)
        public_config.pop("managed_by", None)
        public_config.pop("knowledge_base_scope", None)
        public_config.pop("event_wait", None)
        public_config.pop("admitted_runtime_identity", None)
        for context_key in ("request_context", "tool_runtime"):
            context = public_config.get(context_key)
            if isinstance(context, dict):
                public_context = dict(context)
                public_context.pop("knowledge_base_scope", None)
                public_config[context_key] = public_context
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
        failed_items=None,
        metadata=_public_metadata(job.get("metadata")),
    )


def _config_string(config: dict[str, Any], field_name: str) -> str | None:
    value = config.get(field_name)
    return value if isinstance(value, str) and value else None


def _iso_datetime(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _heartbeat_age_seconds(job: dict[str, Any]) -> tuple[str | None, int | None]:
    parsed = _parse_datetime(job.get("heartbeat_at")) if job.get("status") == "processing" else None
    if job.get("status") != "processing":
        parsed = _parse_datetime(job.get("started_at")) or _parse_datetime(job.get("created_at"))
    if parsed is None:
        return None, None
    age = (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds()
    return parsed.isoformat(), int(max(age, 0))


def _task_blocker(marker: Any) -> BackgroundSubAgentTaskBlocker | None:
    kind = getattr(marker, "kind", None)
    if kind not in {"needs_approval", "needs_reply"}:
        return None
    value = getattr(marker, "value", None)
    marker_value = value if isinstance(value, dict) else {}
    return BackgroundSubAgentTaskBlocker(
        kind="approval" if kind == "needs_approval" else "parent_reply",
        marker_id=str(marker.id),
        source_id=getattr(marker, "source_id", None),
        call_id=_config_string(marker_value, "call_id"),
        parent_call_id=_config_string(marker_value, "parent_call_id"),
        root_call_id=_config_string(marker_value, "root_call_id"),
        created_at=_iso_datetime(getattr(marker, "created_at", None)),
        updated_at=_iso_datetime(getattr(marker, "updated_at", None)),
    )


def _task_status(raw_status: str, *, blocked_on: BackgroundSubAgentTaskBlocker | None, stale: bool) -> str:
    if raw_status in ASYNC_JOB_TERMINAL_STATUSES:
        return public_async_job_status(raw_status)
    if blocked_on is not None:
        return "waiting_for_approval" if blocked_on.kind == "approval" else "waiting_for_parent"
    if stale:
        return "stale"
    return public_async_job_status(raw_status)


async def _active_background_markers_by_job_id(
    jobs: list[dict[str, Any]],
    *,
    user_id: str,
) -> dict[str, Any]:
    conversation_ids: set[str] = set()
    for job in jobs:
        metadata = parse_metadata_dict(job.get("metadata")) or {}
        config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
        conversation_id = _config_string(config, "conversation_id")
        if conversation_id:
            conversation_ids.add(conversation_id)
    if not conversation_ids:
        return {}

    try:
        markers = await ConversationService.list_markers_for_conversations(
            sorted(conversation_ids),
            user_id=user_id,
            state="active",
            limit_per_conversation=200,
        )
    except Exception as exc:  # noqa: BLE001 - marker decoration must not make task listing unavailable.
        logger.warning(
            "Failed to load background sub-agent task markers",
            event="batch.list.task_markers_load_failed",
            data=exception_log_data(exc),
            exc_info=True,
        )
        return {}
    priority = {"needs_approval": 0, "needs_reply": 1}
    markers_by_job_id: dict[str, Any] = {}
    for marker in markers:
        kind = getattr(marker, "kind", None)
        if kind not in priority:
            continue
        value = getattr(marker, "value", None)
        marker_value = value if isinstance(value, dict) else {}
        job_id = _config_string(marker_value, "job_id")
        if not job_id:
            continue
        existing = markers_by_job_id.get(job_id)
        if existing is None or priority[kind] < priority.get(getattr(existing, "kind", ""), 99):
            markers_by_job_id[job_id] = marker
    return markers_by_job_id


def _to_sub_agent_task_projection(
    job: dict[str, Any],
    *,
    active_marker: Any | None = None,
) -> BackgroundSubAgentTaskProjection:
    metadata = parse_metadata_dict(job.get("metadata")) or {}
    config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
    raw_status = str(job.get("status") or "unknown")
    last_activity_at, heartbeat_age = _heartbeat_age_seconds(job)
    stale = bool(
        raw_status == "processing"
        and heartbeat_age is not None
        and heartbeat_age > BACKGROUND_SUB_AGENT_STALE_AFTER_SECONDS
    )
    blocked_on = _task_blocker(active_marker) if active_marker is not None else None
    return BackgroundSubAgentTaskProjection(
        task_id=str(job["id"]),
        status=_task_status(raw_status, blocked_on=blocked_on, stale=stale),
        raw_status=raw_status,
        blocked_on=blocked_on,
        tool_call_id=_config_string(config, "tool_call_id"),
        tool_name=_config_string(config, "tool_name"),
        display_name=_config_string(config, "display_name"),
        display_icon=_config_string(config, "display_icon"),
        display_icon_color=_config_string(config, "display_icon_color"),
        conversation_id=_config_string(config, "conversation_id"),
        message_id=_config_string(config, "message_id"),
        agent_id=_config_string(config, "agent_id"),
        parent_call_id=_config_string(config, "parent_call_id"),
        root_call_id=_config_string(config, "root_call_id"),
        created_by_user_id=job.get("created_by_user_id"),
        created_at=_iso_datetime(job.get("created_at")),
        started_at=_iso_datetime(job.get("started_at")),
        completed_at=_iso_datetime(job.get("completed_at")),
        last_activity_at=last_activity_at,
        heartbeat_age_seconds=heartbeat_age,
        stale=stale,
        error=job.get("error"),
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


@router.post(
    "",
    response_model=OperationJobResponse,
    openapi_extra={"x-agentflow-heavy-route": True},
    dependencies=[authorize(CALLER_OWNED)],
)
async def create_batch(
    request: CompletionRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> OperationJobResponse:
    """Submit a batch job for processing."""
    return await submit_async_operation(request, current_user, idempotency_key=idempotency_key)


@router.post(
    "/upload",
    response_model=OperationJobResponse,
    description=UPLOAD_FORMATS_DESCRIPTION,
    openapi_extra={"x-agentflow-heavy-route": True},
    dependencies=[authorize(CALLER_OWNED)],
)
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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
    offset: int = Query(default=0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(default=None, min_length=1, max_length=2048),
    limit: int = Query(default=100, ge=1, le=MAX_RESULTS_LIMIT),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> JobListResponse:
    """List batch jobs owned by the authenticated user, newest first, one keyset page at a time."""
    # `CompletionRequest.normalize_operation` rewrites `"classify"` → `"label"`
    # before persistence, so jobs land in the store under the canonical name.
    # The filter must apply the same normalization or `?operation=classify`
    # would query `metadata->>'operation' = 'classify'` and match nothing.
    normalized_operation = "label" if operation == "classify" else operation
    skip = legacy_offset(offset, cursor)
    context = _job_list_context(current_user, status=status, operation=normalized_operation)
    jobs, total = await list_jobs(
        user_id=current_user.user_id,
        status=status,
        operation=normalized_operation,
        after=_decode_job_cursor(cursor, context=context),
        limit=limit + 1,
        legacy_offset=skip,
    )
    page, next_cursor = _job_page(jobs, limit=limit, context=context)
    return JobListResponse(
        jobs=[_to_status_response(job) for job in page],
        total=total,
        offset=skip,
        limit=limit,
        has_more=next_cursor is not None,
        next_offset=legacy_next_offset(skip, cursor, returned=len(page), has_more=next_cursor is not None),
        next_cursor=next_cursor,
    )


@router.get("/sub-agent-tasks", response_model=BackgroundSubAgentTaskListResponse)
async def list_background_sub_agent_tasks(
    conversation_id: str | None = Query(
        default=None,
        min_length=1,
        description="Optional conversation id to narrow background sub-agent tasks",
    ),
    offset: int = Query(default=0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(default=None, min_length=1, max_length=2048),
    limit: int = Query(default=100, ge=1, le=MAX_RESULTS_LIMIT),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> BackgroundSubAgentTaskListResponse:
    """List durable background sub-agent tasks as first-class task projections."""
    if conversation_id is not None and conversation_id != conversation_id.strip():
        raise ApiError(
            400, ErrorCode.TASK_CONVERSATION_INVALID, "conversation_id cannot include leading or trailing whitespace"
        )
    skip = legacy_offset(offset, cursor)
    context = _job_list_context(current_user, operation="sub_agent_async", conversation_id=conversation_id)
    jobs, total = await list_jobs(
        user_id=current_user.user_id,
        operation="sub_agent_async",
        conversation_id=conversation_id,
        after=_decode_job_cursor(cursor, context=context),
        limit=limit + 1,
        legacy_offset=skip,
    )
    page, next_cursor = _job_page(jobs, limit=limit, context=context)
    markers_by_job_id = await _active_background_markers_by_job_id(page, user_id=current_user.user_id)
    return BackgroundSubAgentTaskListResponse(
        tasks=[_to_sub_agent_task_projection(job, active_marker=markers_by_job_id.get(str(job["id"]))) for job in page],
        total=total,
        offset=skip,
        limit=limit,
        has_more=next_cursor is not None,
        next_offset=legacy_next_offset(skip, cursor, returned=len(page), has_more=next_cursor is not None),
        next_cursor=next_cursor,
    )


@router.get("/{batch_id}", response_model=JobStatusResponse)
async def get_batch_status(
    batch_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> JobStatusResponse:
    """Get batch job status."""
    job = await get_status(batch_id)
    if not job:
        raise ApiError(404, ErrorCode.BATCH_JOB_NOT_FOUND, "Job not found")
    _require_batch_owner(job, current_user)

    metadata = parse_metadata_dict(job.get("metadata")) or {}
    response = _to_status_response(job)
    if metadata.get("operation") in {"kb_ingest", "kb_reindex"}:
        count_outcomes = count_kb_ingest_outcomes if metadata["operation"] == "kb_ingest" else count_kb_reindex_outcomes
        outcomes = await count_outcomes(batch_id)
        response.failed_items = outcomes["failed_items"]
        response.empty_items = outcomes["empty_items"]
        response.indexed_items = outcomes["indexed_items"]
    return response


async def _batch_status_events(batch_id: str, *, current_user: AuthenticatedPrincipal, poll_interval: float):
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
            completed_at.isoformat() if (completed_at := job.get("completed_at")) else None,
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


@router.get("/{batch_id}/stream", response_class=StreamingResponse, responses=SSE_RESPONSE)
async def stream_batch_status(
    batch_id: str,
    poll_interval: float = Query(
        BATCH_STREAM_DEFAULT_POLL_INTERVAL_SECONDS,
        ge=0.2,
        le=5.0,
        description="Seconds between durable job status checks",
    ),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Stream durable batch/background job status until it reaches a terminal state."""
    job = await get_status(batch_id)
    if not job:
        raise ApiError(404, ErrorCode.BATCH_JOB_NOT_FOUND, "Job not found")
    _require_batch_owner(job, current_user)

    sse_lease = await acquire_sse_slot_or_503(
        tenant_id=current_user.tenant_name,
        user_id=current_user.user_id,
    )
    try:
        return create_sse_response(
            _batch_status_events(batch_id, current_user=current_user, poll_interval=poll_interval),
            cancel_on_disconnect=False,
            sse_lease=sse_lease,
        )
    except BaseException:
        sse_lease.release()
        raise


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
    offset: int = Query(default=0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(default=None, min_length=1, max_length=2048),
    limit: int = Query(default=1000, ge=1, le=MAX_RESULTS_LIMIT),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> JobResultsResponse | Response:
    """Get batch job results in item order; the next page's cursor is `next_cursor` (json) or `X-Next-Cursor`."""
    job = await get_status(batch_id)
    if not job:
        raise ApiError(404, ErrorCode.BATCH_JOB_NOT_FOUND, "Job not found")
    _require_batch_owner(job, current_user)
    skip = legacy_offset(offset, cursor)

    context = listing_context(
        listing="batch_results", tenant=current_user.tenant_name, caller=current_user.user_id, job=batch_id
    )
    after_index = None
    if cursor is not None:
        try:
            after_index = int(
                decode_keyset_cursor(cursor, context=context, order=_RESULT_ORDER, fields=("item_index",))["item_index"]
            )
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, "Invalid or mismatched cursor.") from exc
    rows = await get_results(batch_id, limit=limit + 1, after_index=after_index, legacy_offset=skip)
    results = rows[:limit]
    next_cursor = (
        encode_keyset_cursor({"item_index": str(results[-1]["index"])}, context=context, order=_RESULT_ORDER)
        if len(rows) > limit
        else None
    )
    total = await count_results(batch_id)

    if format == "json":
        return JobResultsResponse(
            id=batch_id,
            status=job["status"],
            offset=skip,
            limit=limit,
            total=total,
            has_more=next_cursor is not None,
            next_offset=legacy_next_offset(skip, cursor, returned=len(results), has_more=next_cursor is not None),
            next_cursor=next_cursor,
            results=results,
        )

    headers = {"X-Next-Cursor": next_cursor} if next_cursor is not None else None
    if format == "jsonl":
        lines = "\n".join(json.dumps(record) for record in results)
        return Response(content=lines, media_type="application/x-ndjson", headers=headers)

    return Response(content=_records_to_csv(results), media_type="text/csv", headers=headers)


class BatchCancellationResponse(BaseModel):
    success: Literal[True]
    id: str
    status: Literal["cancelled"]
    message: str


@router.post("/{batch_id}/cancel", response_model=BatchCancellationResponse, dependencies=[authorize(CALLER_OWNED)])
async def cancel_batch(
    batch_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> dict[str, object]:
    """Request cancellation for a queued, processing, or submitted batch job."""
    job = await get_status(batch_id)
    if not job:
        raise ApiError(404, ErrorCode.BATCH_JOB_NOT_FOUND, "Job not found")

    # Only the batch submitter can cancel. Fail-closed: if the job has no
    # `created_by_user_id` recorded (legacy row, script-created, or a code
    # path that didn't populate the field), reject rather than admit.
    _require_batch_owner(job, current_user)

    metadata_dict = parse_metadata_dict(job.get("metadata"))
    if isinstance(metadata_dict, dict) and metadata_dict.get("operation") == "evaluation_run":
        # Cancelling the job alone would strand its run and leave its in-flight chats running.
        raise ApiError(
            409,
            ErrorCode.EVALUATION_CANCEL_REQUIRED,
            "Evaluation runs are cancelled with POST /api/v1/evals/runs/{run_id}/cancel",
        )
    current_status = str(job.get("status") or "")
    if current_status == "cancelled":
        return {
            "success": True,
            "id": batch_id,
            "status": "cancelled",
            "message": "Batch job already cancelled",
        }
    if current_status in {"completed", "failed", "submission_unknown"}:
        raise ApiError(
            409, ErrorCode.BATCH_CANCEL_CONFLICT, f"Cannot cancel batch job in terminal state '{current_status}'"
        )

    provider_metadata = metadata_dict.get("provider_batch") if isinstance(metadata_dict, dict) else None
    if current_status == "submitted" and isinstance(provider_metadata, dict):
        try:
            await cancel_provider_batch(
                provider_metadata=provider_metadata,
                credential_params=await captured_provider_batch_credentials(
                    tenant_id=current_user.tenant_name, provider_metadata=provider_metadata
                ),
            )
        except ProviderBatchError as exc:
            logger.warning(
                "Provider rejected batch cancellation",
                event="batches.provider_cancel_failed",
                data={"batch_id": batch_id, "error_type": type(exc).__name__, "error": redact_text(str(exc))},
            )
            raise ApiError(
                502,
                ErrorCode.BATCH_CANCEL_FAILED,
                "The provider could not cancel this batch job. Try again, or check the batch with the provider.",
                {"error": redact_text(str(exc), max_chars=500)},
            ) from exc
        except Exception as exc:
            logger.error(
                "Provider batch cancellation failed",
                event="batch.cancel.provider_failed",
                exc_info=True,
                data={"batch_id": batch_id, "user_id": current_user.user_id, "error": str(exc)},
            )
            raise ApiError(502, ErrorCode.BATCH_CANCEL_FAILED, "Provider batch cancellation failed") from exc

    await cancel_call(
        f"batch_{batch_id}",
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
    )

    # A background tool or sub-agent job registers its cancellation handle under its own job id.
    if isinstance(metadata_dict, dict) and metadata_dict.get("operation") in {"tool_async", "sub_agent_async"}:
        await cancel_call(
            batch_id,
            tenant=current_user.tenant_name,
            user_id=current_user.user_id,
        )

    cancelled = await mark_cancelled(batch_id, "Operation cancelled by user request")
    if not cancelled:
        # A concurrent worker transition can make this non-cancellable between reads.
        fresh = await get_status(batch_id)
        raise ApiError(
            409,
            ErrorCode.BATCH_CANCEL_CONFLICT,
            f"Cannot cancel batch job in state '{fresh.get('status') if fresh else 'unknown'}'",
        )

    logger.info(
        "Batch cancellation requested",
        data={"batch_id": batch_id, "user_id": current_user.user_id},
    )
    return {
        "success": True,
        "id": batch_id,
        "status": "cancelled",
        "message": "Batch cancellation requested",
    }


@router.post(
    "/{batch_id}/retry-failed",
    response_model=OperationJobResponse,
    openapi_extra={"x-agentflow-heavy-route": True},
    dependencies=[authorize(CALLER_OWNED)],
)
async def retry_failed_batch_items(
    batch_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> OperationJobResponse:
    """Create a new batch containing only failed items from a previous batch."""
    job = await get_status(batch_id)
    if not job:
        raise ApiError(404, ErrorCode.BATCH_JOB_NOT_FOUND, "Job not found")
    _require_batch_owner(job, current_user)

    if str(job.get("status") or "") == "submission_unknown":
        raise ApiError(
            409,
            ErrorCode.BATCH_SUBMISSION_UNKNOWN,
            "Provider submission outcome is unknown and must be resolved by a tenant admin before retrying",
        )

    metadata = parse_metadata_dict(job.get("metadata"))
    config = metadata.get("config") if isinstance(metadata, dict) else None
    if not isinstance(config, dict):
        raise ApiError(
            409, ErrorCode.BATCH_CONFIG_MISSING, "Batch job cannot be retried because its request config is missing"
        )

    failed_items = await get_failed_items(batch_id)
    if not failed_items:
        raise ApiError(409, ErrorCode.BATCH_NO_FAILED_ITEMS, "Batch job has no failed items to retry")

    try:
        retry_request = CompletionRequest(
            **config,
            items=[item.data for item in failed_items],
        )
    except ValueError as exc:
        raise ApiError(409, ErrorCode.BATCH_RETRY_CONFLICT, f"Batch job cannot be retried: {exc}") from exc

    return await submit_async_operation(
        retry_request,
        current_user,
        retry_of_job_id=batch_id,
        retry_item_indexes=[item.index for item in failed_items],
    )


@router.delete("/{batch_id}", status_code=204, dependencies=[authorize(CALLER_OWNED)])
async def delete_batch(
    batch_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> Response:
    """Delete a completed batch job and its stored results."""
    job = await get_status(batch_id)
    if not job:
        raise ApiError(404, ErrorCode.BATCH_JOB_NOT_FOUND, "Job not found")
    _require_batch_owner(job, current_user)
    if str(job.get("status") or "") in {"queued", "processing", "submitted", "submission_unknown"}:
        raise ApiError(409, ErrorCode.BATCH_DELETE_CONFLICT, "Cancel the batch before deleting it")
    try:
        deleted = await delete_job(batch_id)
    except BatchJobDeletionConflict as exc:
        raise ApiError(409, ErrorCode.BATCH_DELETE_CONFLICT, str(exc)) from exc
    if not deleted:
        raise ApiError(404, ErrorCode.BATCH_JOB_NOT_FOUND, "Job not found")
    return Response(status_code=204)
