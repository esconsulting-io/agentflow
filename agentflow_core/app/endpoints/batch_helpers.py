"""Shared helpers for operation-backed batch endpoints."""

from __future__ import annotations

from typing import Any
import uuid

from fastapi import HTTPException

from agentflow_core.app.api_errors import ApiError
from agentflow_core.batch.job_store import create_job, find_job_by_idempotency_key
from agentflow_core.batch.models import CompletionRequest, OperationJobResponse
from agentflow_core.batch.provider_batches import (
    ProviderBatchError,
    is_provider_batch_request,
    resolved_request_response_format,
    validate_provider_batch_request,
)
from agentflow_core.database.errors import ConstraintViolation
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.execution.scoped_runtime import capture_runtime_model_policy_overlay
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.job_admission import JobMetadata
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.llm.model_registry import temperature_range_error
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import resolve_tenant_model

MAX_RESULTS_LIMIT = 10_000
_MISSING_BUDGET_CONTEXT = object()


def _require_idempotent_budget_context(
    existing_metadata: dict[str, Any], expected_budget_context: dict[str, Any]
) -> None:
    if existing_metadata.get("budget_context", _MISSING_BUDGET_CONTEXT) != expected_budget_context:
        raise ApiError(
            409,
            ErrorCode.BATCH_BUDGET_MISMATCH,
            "An existing batch job was created under a different runtime budget context.",
        )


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
        raise ApiError(503, ErrorCode.BATCH_BUDGET_UNAVAILABLE, "Budget context is unavailable for batch execution.")
    model_policy_overlay = capture_runtime_model_policy_overlay(current_user)
    runtime_scope_snapshot = RuntimeScopeSnapshot.capture(current_user)
    expected_overlay = model_policy_overlay.to_payload() if model_policy_overlay is not None else None
    expected_scope_snapshot = runtime_scope_snapshot.to_payload() if runtime_scope_snapshot is not None else None
    if request.model is None:
        response_format = resolved_request_response_format(request)
        response_format_type = response_format.get("type") if response_format else None
        try:
            resolved = await resolve_tenant_model(
                tenant,
                None,
                task=f"the {request.operation or 'batch'} operation",
                principal=current_user,
                require_json_object=response_format_type == "json_object",
                require_json_schema=response_format_type == "json_schema",
            )
        except TenantModelPolicyError as exc:
            raise ApiError(422, ErrorCode.TENANT_MODEL_POLICY_VIOLATION, str(exc)) from exc
        request = request.model_copy(update={"model": resolved.model})
    if is_provider_batch_request(request):
        try:
            await validate_provider_batch_request(request, tenant, principal=current_user)
        except (ProviderBatchError, RuntimeError) as exc:
            raise ApiError(400, ErrorCode.BATCH_SUBMISSION_INVALID, str(exc)) from exc
    if idempotency_key:
        existing = await find_job_by_idempotency_key(
            user_id=user_id,
            idempotency_key=idempotency_key,
        )
        if existing:
            existing_metadata = parse_metadata_dict(existing.get("metadata")) or {}
            if existing_metadata.get("model_policy_overlay", object()) != expected_overlay:
                raise ApiError(
                    409,
                    ErrorCode.BATCH_POLICY_MISMATCH,
                    "An existing batch job was created under a different runtime model policy.",
                )
            if existing_metadata.get("runtime_scope_snapshot", object()) != expected_scope_snapshot:
                raise ApiError(
                    409,
                    ErrorCode.BATCH_SCOPE_MISMATCH,
                    "An existing batch job was created under a different runtime scope.",
                )
            _require_idempotent_budget_context(
                existing_metadata,
                current_user.runtime_budget_context.model_dump(mode="json", by_alias=True),
            )
            return OperationJobResponse(
                id=existing["id"],
                status=existing["status"],
                total_items=existing["total_items"],
            )

    if (
        request.model is not None
        and request.temperature is not None
        and (error := temperature_range_error(request.model, request.temperature))
    ):
        raise ApiError(422, ErrorCode.BATCH_TEMPERATURE_INVALID, error)

    job_id = str(uuid.uuid4())
    items_serialized = request.serialized_items()
    metadata = JobMetadata(
        operation=request.operation,
        config=request.serialized_config(),
        idempotency_key=idempotency_key,
        retry_of_job_id=retry_of_job_id,
        retry_item_indexes=retry_item_indexes,
        budget_context=current_user.runtime_budget_context.model_dump(mode="json", by_alias=True),
        model_policy_overlay=model_policy_overlay,
        runtime_scope_snapshot=runtime_scope_snapshot,
    )

    try:
        await create_job(
            job_id=job_id,
            user_id=user_id,
            items=items_serialized,
            metadata=metadata,
        )
    except ConstraintViolation as exc:
        if idempotency_key:
            existing = await find_job_by_idempotency_key(
                user_id=user_id,
                idempotency_key=idempotency_key,
            )
            if existing:
                existing_metadata = parse_metadata_dict(existing.get("metadata")) or {}
                if existing_metadata.get("model_policy_overlay", object()) != expected_overlay:
                    raise ApiError(
                        409,
                        ErrorCode.BATCH_POLICY_MISMATCH,
                        "An existing batch job was created under a different runtime model policy.",
                    ) from exc
                if existing_metadata.get("runtime_scope_snapshot", object()) != expected_scope_snapshot:
                    raise ApiError(
                        409,
                        ErrorCode.BATCH_SCOPE_MISMATCH,
                        "An existing batch job was created under a different runtime scope.",
                    ) from exc
                try:
                    _require_idempotent_budget_context(
                        existing_metadata,
                        current_user.runtime_budget_context.model_dump(mode="json", by_alias=True),
                    )
                except HTTPException as conflict:
                    raise conflict from exc
                return OperationJobResponse(
                    id=existing["id"],
                    status=existing["status"],
                    total_items=existing["total_items"],
                )
        raise

    return OperationJobResponse(id=job_id, total_items=len(request.items))
