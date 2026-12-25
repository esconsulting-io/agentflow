# pyright: reportArgumentType=false
"""
Batch job processor.

Handles background processing of batch jobs submitted via the API.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import contextlib
from datetime import datetime
import hashlib
import time
from typing import Any, assert_never
import uuid

from pydantic import ValidationError

from agentflow_core.batch import async_job_payloads, refresh, webhooks
from agentflow_core.batch.checkpoint_results import _format_checkpoint_results
from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_store import (
    PendingJobItem,
    ProviderPollOwnership,
    cancel_provider_batch_poll,
    checkpoint_provider_batch_submission_intent,
    complete_provider_batch_poll,
    count_item_statuses,
    fail_provider_batch_poll,
    get_pending_items,
    get_status,
    mark_completed,
    mark_failed,
    mark_processing,
    mark_provider_batch_submitted,
    monitor_job_lease,
    processing_attempt_finished,
    refresh_processing_lease,
    release_provider_poll_lease,
    run_with_provider_poll_lease,
    save_results,
    verify_provider_poll_ownership,
)
from agentflow_core.batch.kb_ingest_steps import _begin_kb_source_records, _ingest_kb_source
from agentflow_core.batch.models import CompletionRequest
from agentflow_core.batch.provider_batch_pricing import (
    _provider_batch_rate_card_breakdown,
    _provider_batch_service_tier,
    _provider_batch_usage_items,
    _provider_batch_usage_totals,
    _provider_receipt_breakdown,
    _provider_reported_batch_cost_usd,
    _provider_zero_charge_breakdown,
    _serialize_provider_charge_plan,
    deserialize_provider_charge_plan,
)
from agentflow_core.batch.provider_batches import (
    ProviderBatchCancelled,
    ProviderBatchCompleted,
    ProviderBatchCredentialUnavailableError,
    ProviderBatchError,
    ProviderBatchFailed,
    ProviderBatchNotAcceptedError,
    ProviderBatchPending,
    ProviderBatchSubmission,
    _provider_batch_item_count,
    _validate_provider_item_results,
    build_provider_batch_work_items,
    cancel_provider_batch,
    captured_provider_batch_credentials,
    poll_provider_batch,
    request_model,
    resolved_provider_batch_request,
    submit_provider_batch,
    validate_provider_batch_model,
)
from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt, load_provider_dispatch_attempt
from agentflow_core.cancellation import OperationCancelled, deregister_call
from agentflow_core.context.call_registration import register_call
from agentflow_core.context.tool_context import (
    build_internal_proxy_principal,
    set_tenant_context,
)
from agentflow_core.database.connection import (
    set_current_tenant,
)
from agentflow_core.database.job_control.job_claim import (
    BatchJobClaimLost,
    BatchJobOwnership,
)
from agentflow_core.execution.model_policy_snapshot import (
    RuntimeModelPolicyOverlay,
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot, require_runtime_scope_snapshot
from agentflow_core.identity.principal import AuthenticatedPrincipal, current_auth_principal
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.source_files import SourceProcessingFailure, fail_source_processing
from agentflow_core.llm.billing import usage_recording
from agentflow_core.llm.billing.dispatch_admission import (
    PROVIDER_BATCH_DISPATCH_OPERATION,
    arm_provider_dispatch_accounting,
)
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan, capture_provider_charge_plan
from agentflow_core.llm.billing.usage_recording import (
    record_provider_attempt_failure,
    require_provider_execution_accounting,
)
from agentflow_core.llm.providers.errors import ProviderRequestNotSent
from agentflow_core.llm.task_executor import execute_operation
from agentflow_core.llm.tenant_resolution import resolve_tenant_litellm_credentials
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext, budget_context_scope
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.validation import require_trimmed_str

logger = get_logger()
BATCH_COMPLETION_CHUNK_SIZE = 100
KB_INGEST_FETCH_LIMIT = 100
# Hard cap on how long a single batch chunk may run before we abort the
# job. The lease-recovery sweep at `recover_stale_batch_jobs` requeues
# jobs whose typed lease expires, but that only frees
# the database row — the worker thread is still awaiting the hung
# `execute_operation` call. Bounding the per-chunk wait here unblocks
# the worker so it can pick up other queued jobs while the recovery
# sweep handles the requeue. 1800s aligns with the stale-lease window.
BATCH_CHUNK_TIMEOUT_SECONDS = 1800.0


async def provider_batch_dispatch_attempt(
    job_id: str, provider_metadata: dict[str, Any], *, tenant_id: str
) -> ProviderDispatchAttempt:
    """Load the attempt this job was admitted under from its submission checkpoint."""
    submission = provider_metadata.get("submission")
    reference = submission.get("agentflow_dispatch_attempt") if isinstance(submission, dict) else None
    if (
        not isinstance(reference, dict)
        or set(reference) != {"attempt_id", "usage_event_key"}
        or any(type(value) is not str or not value for value in reference.values())
    ):
        raise ProviderBatchError(f"Provider batch {job_id} has no admitted dispatch attempt")
    try:
        return await load_provider_dispatch_attempt(
            tenant_id=tenant_id,
            attempt_id=reference["attempt_id"],
            usage_event_key=reference["usage_event_key"],
        )
    except ValueError as exc:
        raise ProviderBatchError(f"Provider batch {job_id} admitted dispatch attempt is unreadable: {exc}") from exc


async def _record_provider_batch_usage_event(
    *,
    job_id: str,
    request: CompletionRequest,
    tenant_id: str | None,
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
    owner_user_id: str | None = None,
    job_created_at: datetime | None = None,
    success: bool = True,
    provider_backed_zero_charge: bool = False,
) -> None:
    require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
    if not tenant_id:
        return None
    provider = str(provider_metadata.get("provider") or "").lower()
    model = str(provider_metadata.get("model") or request.model or "")
    if not model:
        raise ProviderBatchError(f"Provider batch {job_id} reached a terminal state without a billable model")
    charge_plan = deserialize_provider_charge_plan(provider_metadata)
    if charge_plan.provider != provider:
        raise ProviderBatchError(f"Provider batch {job_id} billing provider does not match its captured charge plan")
    dispatch_attempt = await provider_batch_dispatch_attempt(job_id, provider_metadata, tenant_id=tenant_id)

    provider_cost = _provider_reported_batch_cost_usd(provider, provider_metadata, item_results)
    if provider == "xai" and provider_cost is None:
        raise ProviderBatchError(f"xAI provider batch {job_id} reached a terminal state without provider-reported cost")
    usage_items, usage_source = _provider_batch_usage_items(provider_metadata, item_results)
    usage_totals = _provider_batch_usage_totals(usage_items)
    if usage_totals is None:
        if provider_cost is None and not provider_backed_zero_charge:
            raise ProviderBatchError(f"Provider batch {job_id} reached a terminal state without billable usage details")
        usage_totals = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
        }
        if provider_backed_zero_charge:
            usage_source = "provider_terminal_results"
    requested_model = request_model(request)
    served_model = model
    budget_context, runtime_scope_snapshot, missing_scope_snapshot = await _provider_batch_usage_context(job_id=job_id)
    breakdown: dict[str, Any]
    if provider_cost is not None:
        breakdown = _provider_receipt_breakdown(provider_cost, model=model, provider=provider)
    elif provider_backed_zero_charge:
        breakdown = _provider_zero_charge_breakdown(job_id, provider_metadata, model=model, provider=provider)
    elif charge_plan.rate_card is not None:
        breakdown = _provider_batch_rate_card_breakdown(
            charge_plan=charge_plan,
            requested_model=requested_model,
            resolved_model=model,
            usage_items=usage_items,
        )
        batch_provider_models = breakdown["pricing_basis"]["batch_provider_models"]
        if len(batch_provider_models) == 1:
            served_model = batch_provider_models[0]
    else:
        raise ProviderBatchError(
            f"Provider batch {job_id} reached a terminal state without a captured rate card or authoritative receipt"
        )

    usage_principal = (
        build_internal_proxy_principal(
            tenant_id=tenant_id,
            user_id=owner_user_id,
            runtime_budget_context=budget_context,
            runtime_scope_snapshot=runtime_scope_snapshot,
        )
        if owner_user_id
        else None
    )
    principal_token = current_auth_principal.set(usage_principal)
    try:
        usage_recorded = await usage_recording.record_llm_usage_event(
            tenant_id=tenant_id,
            context=None,
            model=served_model,
            input_tokens=usage_totals["input_tokens"],
            output_tokens=usage_totals["output_tokens"],
            cached_tokens=usage_totals["cached_tokens"],
            cache_write_tokens=usage_totals["cache_write_tokens"],
            reasoning_tokens=usage_totals["reasoning_tokens"],
            input_cost_usd=breakdown["input_cost_usd"],
            output_cost_usd=breakdown["output_cost_usd"],
            cached_cost_usd=breakdown["cached_cost_usd"],
            cache_write_cost_usd=breakdown["cache_write_cost_usd"],
            total_cost_usd=breakdown["total_cost_usd"],
            pricing_version=breakdown["pricing_version"],
            pricing_basis={
                **breakdown["pricing_basis"],
                "provider_batch": True,
                "provider_batch_id": provider_metadata.get("provider_batch_id"),
            },
            execution_charge=breakdown["execution_charge"],
            installation_id=charge_plan.installation_id,
            billing_scope_id=charge_plan.billing_scope_id,
            credential_version_id=charge_plan.credential_version_id,
            rate_card_id=(charge_plan.rate_card_id if breakdown["execution_charge"].source == "rate_card" else None),
            billing_provider=provider,
            requested_model_name=requested_model,
            resolved_model_name=model,
            served_model_name=served_model,
            usage_event_key=dispatch_attempt.usage_event_key,
            provider_dispatch_attempt=dispatch_attempt,
            success=success,
            metadata={
                "operation": "provider_batch",
                "batch_job_id": job_id,
                "provider_batch_id": provider_metadata.get("provider_batch_id"),
                "provider_batch_status": provider_metadata.get("provider_status"),
                "request_counts": provider_metadata.get("request_counts"),
                "item_count": provider_metadata.get("item_count"),
                "usage_source": usage_source,
                "runtime_scope_snapshot_unavailable": missing_scope_snapshot,
            },
            event_created_at=job_created_at,
        )
        if not usage_recorded:
            raise ProviderBatchError(f"Provider batch {job_id} usage row could not be enqueued")
        return None
    finally:
        current_auth_principal.reset(principal_token)


async def _record_terminal_provider_batch_spend(
    *,
    job_id: str,
    request: CompletionRequest,
    tenant_id: str | None,
    owner_user_id: str | None,
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
    billable_results_complete: bool,
    job_created_at: datetime | None,
    success: bool,
) -> None:
    provider = str(provider_metadata.get("provider") or "").lower()
    provider_receipt = _provider_reported_batch_cost_usd(provider, provider_metadata, item_results)
    usage_items, usage_source = _provider_batch_usage_items(provider_metadata, item_results)
    expected_count = _provider_batch_item_count(provider_metadata)
    provider_backed_zero_charge = False
    if provider_receipt is not None and provider_receipt.source.startswith("usage."):
        if not billable_results_complete:
            raise ProviderBatchError(f"Provider batch {job_id} has no complete provider billable-results evidence")
        _validate_provider_item_results(job_id, item_results, expected_count, require_complete=False)
    elif provider_receipt is None and usage_source != "provider_metadata":
        if not billable_results_complete:
            raise ProviderBatchError(f"Provider batch {job_id} has no complete provider billable-results evidence")
        _validate_provider_item_results(job_id, item_results, expected_count, require_complete=False)
        successful_results = [result for result in item_results if result["success"]]
        for result in successful_results:
            if not isinstance(result.get("usage"), dict):
                raise ProviderBatchError(
                    f"Provider batch {job_id} returned a successful item without provider usage evidence"
                )
        provider_backed_zero_charge = not usage_items
    if provider_receipt is None and not usage_items and not provider_backed_zero_charge:
        raise ProviderBatchError(f"Provider batch {job_id} reached a terminal state without exact spend evidence")
    await _record_provider_batch_usage_event(
        job_id=job_id,
        request=request,
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        provider_metadata=provider_metadata,
        item_results=item_results,
        job_created_at=job_created_at,
        success=success,
        provider_backed_zero_charge=provider_backed_zero_charge,
    )


async def _record_provider_batch_spend_or_release_for_retry(
    *,
    ownership: ProviderPollOwnership,
    request: CompletionRequest,
    tenant_id: str | None,
    owner_user_id: str | None,
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
    billable_results_complete: bool,
    job_created_at: datetime | None,
    success: bool,
) -> bool | None:
    """Return a lease-release result only when local accounting must retry."""
    try:
        await _record_terminal_provider_batch_spend(
            job_id=ownership.job_id,
            request=request,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            provider_metadata=provider_metadata,
            item_results=item_results,
            billable_results_complete=billable_results_complete,
            job_created_at=job_created_at,
            success=success,
        )
    except (BatchJobClaimLost, asyncio.CancelledError):
        raise
    except Exception as exc:
        logger.error(
            "Provider batch reached a terminal provider state but local spend accounting must retry",
            event="provider_batch.accounting_retry",
            data={"job_id": ownership.job_id, "tenant_id": tenant_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        return await release_provider_poll_lease(ownership, provider_metadata)
    return None


async def _finish_batch_job_without_pending_items(
    *,
    ownership: BatchJobOwnership,
    request: CompletionRequest,
    tenant_id: str | None,
) -> bool:
    """Complete a recovered job whose item rows are already terminal."""
    job_id = ownership.job_id
    status_counts = await count_item_statuses(job_id)
    if not status_counts:
        error = "Batch job has no item checkpoints to process"
        failed = await mark_failed(ownership, error)
        if failed:
            await webhooks.deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
        else:
            current = await get_status(job_id)
            logger.warning(
                "Batch job has no item checkpoints but mark_failed did not advance the job",
                data={
                    "job_id": job_id,
                    "tenant_id": tenant_id,
                    "current_status": current.get("status") if current else None,
                },
                event="batch_job.mark_failed_not_advanced",
            )
        logger.warning(error, data={"job_id": job_id, "tenant_id": tenant_id}, event="batch_job.no_item_checkpoints")
        return False

    failed_items = int(status_counts.get("failed", 0))
    if failed_items == sum(status_counts.values()):
        error = f"All {failed_items} items failed"
        failed = await mark_failed(ownership, error)
        if failed:
            await webhooks.deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
        else:
            current = await get_status(job_id)
            logger.warning(
                "Batch job has only failed item checkpoints but mark_failed did not advance the job",
                data={
                    "job_id": job_id,
                    "tenant_id": tenant_id,
                    "current_status": current.get("status") if current else None,
                },
                event="batch_job.mark_failed_not_advanced",
            )
        logger.warning(error, data={"job_id": job_id, "tenant_id": tenant_id}, event="batch_job.all_items_failed")
        return False

    completed = await mark_completed(ownership)
    if not completed:
        current = await get_status(job_id)
        current_status = current.get("status") if current else None
        if current_status == "cancelled":
            logger.info(
                "Batch job has no pending items and remains cancelled by user request",
                data={"job_id": job_id, "tenant_id": tenant_id},
            )
        else:
            logger.warning(
                "Batch job has no pending items but mark_completed did not advance the job",
                data={"job_id": job_id, "tenant_id": tenant_id, "current_status": current_status},
                event="batch_job.mark_completed_not_advanced",
            )
        return False
    await webhooks.deliver_batch_webhook(job_id=job_id, request=request, status="completed", tenant_id=tenant_id)
    logger.info(
        f"Batch job {job_id} completed from checkpoint with no pending items",
        data={"job_id": job_id, "tenant_id": tenant_id},
    )
    return True


def _completion_request_with_fallback_item(
    current: CompletionRequest | None,
    request_payload: dict[str, Any],
) -> CompletionRequest:
    """Build a CompletionRequest from the worker's flat payload for config-only access.

    ``request_payload`` legitimately arrives without items because the worker
    stores items in a separate ``batch_job_items`` table. The placeholder
    ``[{"content": ""}]`` exists solely to satisfy ``CompletionRequest``'s
    non-empty ``items`` validator and never leaks to a provider call. Every
    call site either (a) overrides items with hydrated ``batch_job_items``
    rows before the LLM dispatch (the per-chunk rebuild at line 331), or
    (b) doesn't use ``request.items`` at all — webhook delivery only reads
    ``webhook_url`` / headers, and the polling path only consults
    ``request.model``.
    """
    if current is not None:
        return current
    payload = {
        key: value
        for key, value in request_payload.items()
        if key not in {"model_policy_overlay", "budget_context", "runtime_scope_snapshot"}
    }
    payload.setdefault("items", [{"content": ""}])
    return CompletionRequest.model_validate(payload)


async def _execute_batch_chunk(
    config: Any,
    *,
    job_id: str,
    pending_items: list[PendingJobItem],
    tenant_id: str,
    user_id: str,
    budget_context: BudgetContext,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    max_concurrent: int,
    cancellation_token: asyncio.Event,
) -> list[dict[str, Any]]:
    """Run one chunk of a batch completion job as the submitter, bounded by the chunk timeout."""
    batch_principal = build_internal_proxy_principal(
        tenant_id=tenant_id,
        user_id=user_id,
        runtime_budget_context=budget_context,
        runtime_scope_snapshot=runtime_scope_snapshot,
    )
    principal_token = current_auth_principal.set(batch_principal)
    try:
        with (
            budget_context_scope(budget_context),
            runtime_model_policy_overlay_scope(
                model_policy_overlay,
                principal=batch_principal,
            ),
        ):
            return await asyncio.wait_for(
                execute_operation(
                    config,
                    tenant_id=tenant_id,
                    max_concurrent=max_concurrent,
                    cancellation_token=cancellation_token,
                    usage_event_keys=[f"batch_usage_{job_id}_{pending_item.index}" for pending_item in pending_items],
                ),
                timeout=BATCH_CHUNK_TIMEOUT_SECONDS,
            )
    finally:
        current_auth_principal.reset(principal_token)


async def _complete_batch_job(
    ownership: BatchJobOwnership,
    *,
    job_id: str,
    request: CompletionRequest,
    tenant_id: str | None,
    total_items: int,
    successful_items: int,
) -> None:
    """Mark a fully executed batch job completed and deliver its completed webhook."""
    completed = await mark_completed(ownership)
    if not completed:
        await _log_batch_completion_not_advanced(job_id=job_id, tenant_id=tenant_id)
        return
    await webhooks.deliver_batch_webhook(job_id=job_id, request=request, status="completed", tenant_id=tenant_id)

    logger.info(
        f"Batch job {job_id} completed successfully",
        data={
            "job_id": job_id,
            "tenant_id": tenant_id,
            "total_items": total_items,
            "successful_items": successful_items,
        },
    )


async def _log_batch_completion_not_advanced(*, job_id: str, tenant_id: str | None) -> None:
    current = await get_status(job_id)
    current_status = current.get("status") if current else None
    if current_status == "cancelled":
        logger.info(
            "Batch job completed work but remains cancelled by user request",
            data={"job_id": job_id, "tenant_id": tenant_id},
        )
    else:
        # `mark_completed` only returns False when the row has
        # already moved off `processing` (cancellation, manual
        # status change, or row deletion). Firing the
        # "completed" webhook in that state would lie to the
        # caller — log the anomaly and skip the webhook.
        logger.warning(
            "Skipping completed webhook because mark_completed did not advance the job",
            data={"job_id": job_id, "tenant_id": tenant_id, "current_status": current_status},
            event="batch_job.completed_webhook_skipped",
        )


async def _deliver_batch_webhook_quietly(
    job_id: str,
    request: CompletionRequest | None,
    request_payload: dict[str, Any],
    status: str,
    tenant_id: str | None,
) -> None:
    """Best-effort terminal webhook; delivery failures never mask the job outcome."""
    with contextlib.suppress(Exception):
        webhook_request = _completion_request_with_fallback_item(request, request_payload)
        await webhooks.deliver_batch_webhook(job_id=job_id, request=webhook_request, status=status, tenant_id=tenant_id)


async def process_batch_job(
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str | None,
    user_id: str | None = None,
) -> None:
    """
    Process a batch job in the background.

    Args:
        job_id: Unique job identifier
        request_payload: Serialized CompletionRequest
        tenant_id: Tenant identifier for multi-tenancy
        user_id: Auth0 user id of the submitter, recorded as the
            cancellation owner. Required when the job is spawned from
            the batch worker or FastAPI BackgroundTasks, where the
            request ContextVars are already torn down and
            `register_call` can't auto-capture.
    """
    ownership = await mark_processing(job_id)
    if ownership is None:
        logger.info(
            "Skipping batch job processing because job is not queued",
            data={"job_id": job_id, "tenant_id": tenant_id},
        )
        return
    batch_call_id = f"batch_{job_id}"
    try:
        model_policy_overlay = require_runtime_model_policy_overlay(request_payload, owner="batch completion job")
        budget_context = require_runtime_budget_context(request_payload, owner="batch completion job")
        runtime_scope_snapshot = require_runtime_scope_snapshot(request_payload, owner="batch completion job")
        resolved_tenant_id = require_trimmed_str(tenant_id, "tenant_id")
        resolved_user_id = require_trimmed_str(user_id, "user_id")
        cancellation_token = await register_call(batch_call_id, tenant=tenant_id, user_id=user_id)
    except Exception as exc:
        await mark_failed(ownership, str(exc))
        raise
    webhook_request: CompletionRequest | None = None
    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(ownership=ownership, role="batch", stop_event=heartbeat_stop)

    try:
        request_for_config = _completion_request_with_fallback_item(None, request_payload)
        webhook_request = request_for_config
        max_concurrent = request_for_config.max_concurrent or 10
        chunk_size = max(BATCH_COMPLETION_CHUNK_SIZE, max_concurrent)
        total_items = 0
        successful_items = 0
        while True:
            pending_items = await get_pending_items(job_id, limit=chunk_size)
            if not pending_items:
                if total_items == 0:
                    await _finish_batch_job_without_pending_items(
                        ownership=ownership,
                        request=request_for_config,
                        tenant_id=tenant_id,
                    )
                    return
                break

            if cancellation_token.is_set():
                raise OperationCancelled("batch")
            payload = dict(request_payload)
            payload["items"] = [item.data for item in pending_items]
            request = _completion_request_with_fallback_item(None, payload)
            webhook_request = request
            config = request.to_config()
            item_chunk = [
                (pending_item.index, config_item)
                for pending_item, config_item in zip(pending_items, config.items, strict=True)
            ]
            results = await _execute_batch_chunk(
                config,
                job_id=job_id,
                pending_items=pending_items,
                tenant_id=resolved_tenant_id,
                user_id=resolved_user_id,
                budget_context=budget_context,
                runtime_scope_snapshot=runtime_scope_snapshot,
                model_policy_overlay=model_policy_overlay,
                max_concurrent=max_concurrent,
                cancellation_token=cancellation_token,
            )
            chunk_formatted = _format_checkpoint_results(job_id=job_id, item_chunk=item_chunk, results=results)
            total_items += len(chunk_formatted)
            successful_items += sum(1 for record in chunk_formatted if record["success"])
            await save_results(ownership, chunk_formatted)
            refreshed = await refresh_processing_lease(ownership)
            if refreshed is None:
                logger.info(
                    "Stopping batch job because the processing lease is no longer active",
                    data={"job_id": job_id, "tenant_id": tenant_id},
                )
                return

            ownership = refreshed

        await _complete_batch_job(
            ownership,
            job_id=job_id,
            request=request,
            tenant_id=tenant_id,
            total_items=total_items,
            successful_items=successful_items,
        )
    except OperationCancelled:
        await mark_cancelled(job_id, "Operation cancelled by user request")
        await _deliver_batch_webhook_quietly(job_id, webhook_request, request_payload, "cancelled", tenant_id)
        logger.info(
            f"Batch job {job_id} cancelled",
            data={"job_id": job_id, "tenant_id": tenant_id},
        )
    except BatchJobClaimLost:
        logger.info(
            "Stopping batch job because its processing claim was lost",
            data={"job_id": job_id, "tenant_id": tenant_id},
        )
    except asyncio.TimeoutError:
        # `str(asyncio.TimeoutError())` is the empty string, so falling through
        # to the broad handler below would persist a blank `error` column —
        # operators couldn't tell a hung chunk from any other failure.
        timeout_message = f"Batch chunk timed out after {BATCH_CHUNK_TIMEOUT_SECONDS}s"
        logger.error(timeout_message, data={"job_id": job_id, "tenant_id": tenant_id}, event="batch_job.timed_out")
        if await mark_failed(ownership, timeout_message):
            await _deliver_batch_webhook_quietly(job_id, webhook_request, request_payload, "failed", tenant_id)
    except Exception as exc:
        logger.error(
            "Batch job failed",
            exc_info=True,
            data={"job_id": job_id, "tenant_id": tenant_id, "error": redact_text(str(exc), max_chars=500)},
            event="batch_job.failed",
        )
        if await mark_failed(ownership, str(exc)):
            await _deliver_batch_webhook_quietly(job_id, webhook_request, request_payload, "failed", tenant_id)
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await deregister_call(batch_call_id)


async def _provider_batch_job_context(*, job_id: str) -> tuple[BudgetContext, RuntimeScopeSnapshot | None]:
    """Restore the caller's funding and scope snapshots, never the worker's."""
    job = await get_status(job_id)
    if job is None:
        raise ProviderBatchError(f"Provider batch job {job_id} is missing")
    metadata = job["metadata"]
    try:
        budget_context = BudgetContext.model_validate(metadata.get("budget_context"))
    except ValidationError as exc:
        raise ProviderBatchError(f"Provider batch job {job_id} has no valid trusted funding context") from exc
    try:
        runtime_scope_snapshot = require_runtime_scope_snapshot(metadata, owner="provider batch job")
    except ValueError as exc:
        raise ProviderBatchError(f"Provider batch job {job_id} has no valid runtime scope snapshot") from exc
    return budget_context, runtime_scope_snapshot


async def _provider_batch_usage_context(*, job_id: str) -> tuple[BudgetContext, RuntimeScopeSnapshot | None, bool]:
    """Load funding for unavoidable spend accounting, allowing an unrecoverable legacy scope marker."""
    job = await get_status(job_id)
    if job is None:
        raise ProviderBatchError(f"Provider batch job {job_id} is missing")
    metadata = job.get("metadata")
    if not isinstance(metadata, dict):
        raise ProviderBatchError(f"Provider batch job {job_id} has no metadata")
    try:
        budget_context = BudgetContext.model_validate(metadata.get("budget_context"))
    except ValidationError as exc:
        raise ProviderBatchError(f"Provider batch job {job_id} has no valid trusted funding context") from exc
    try:
        runtime_scope_snapshot = require_runtime_scope_snapshot(metadata, owner="provider batch job")
    except ValueError:
        return budget_context, None, True
    return budget_context, runtime_scope_snapshot, False


async def _admit_provider_batch_attempt(
    *,
    ownership: BatchJobOwnership,
    tenant_id: str,
    owner_user_id: str,
    requested_model: str,
    request: CompletionRequest,
    charge_plan: ProviderChargePlan,
) -> ProviderDispatchAttempt:
    """Admit the whole job as one paid exit before any provider network call.

    The attempt captures the job's immutable price snapshot, its funding and a
    hold sized as the sum of every item's chat estimate. Settlement later
    checks each billed line against that snapshot.
    """
    model = request_model(request)
    work_items, _response_format = build_provider_batch_work_items(request)
    budget_context, runtime_scope_snapshot = await _provider_batch_job_context(job_id=ownership.job_id)
    principal_token = current_auth_principal.set(
        build_internal_proxy_principal(
            tenant_id=tenant_id,
            user_id=owner_user_id,
            runtime_budget_context=budget_context,
            runtime_scope_snapshot=runtime_scope_snapshot,
        )
    )
    try:
        with budget_context_scope(budget_context):
            attempt = await arm_provider_dispatch_accounting(
                tenant_id=tenant_id,
                model=model,
                # One attempt per processing claim: a re-claimed job never reuses
                # an earlier claim's admission.
                usage_event_key=f"provider_batch_usage_{ownership.job_id}:{ownership.token}",
                operation=PROVIDER_BATCH_DISPATCH_OPERATION,
                charge_plan=charge_plan,
                request_params={
                    "model": model,
                    "max_tokens": request.max_tokens,
                    "items": [item.messages for item in work_items],
                },
                requested_model_name=requested_model,
                resolved_model_name=model,
            )
    finally:
        current_auth_principal.reset(principal_token)
    if attempt is None:
        raise ProviderBatchError(f"Provider batch job {ownership.job_id} was not durably admitted")
    return attempt


async def _record_unsent_provider_batch_attempt(
    attempt: ProviderDispatchAttempt,
    *,
    tenant_id: str,
    charge_plan: ProviderChargePlan,
    model: str,
    provider_started: bool,
    error_type: str,
) -> None:
    """Close an admitted attempt whose batch the provider never accepted; its hold is released."""
    await record_provider_attempt_failure(
        tenant_id=tenant_id,
        context=None,
        model=model,
        operation=PROVIDER_BATCH_DISPATCH_OPERATION,
        usage_event_key=attempt.usage_event_key,
        provider_dispatch_attempt=attempt,
        provider_started=provider_started,
        no_spend_proven=True,
        duration_ms=0,
        error_type=error_type,
        billing_provider=charge_plan.provider,
        resolved_model_name=model,
    )


async def _record_unsent_provider_batch_attempt_if_admitted(
    attempt: ProviderDispatchAttempt | None,
    *,
    tenant_id: str,
    charge_plan: ProviderChargePlan | None,
    request: CompletionRequest | None,
    provider_started: bool,
    error_type: str,
) -> None:
    if attempt is not None and charge_plan is not None and request is not None:
        await _record_unsent_provider_batch_attempt(
            attempt,
            tenant_id=tenant_id,
            charge_plan=charge_plan,
            model=request_model(request),
            provider_started=provider_started,
            error_type=error_type,
        )


async def _resolve_provider_batch_request_as(
    request: CompletionRequest,
    *,
    tenant_id: str,
    budget_context: BudgetContext,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    batch_principal: AuthenticatedPrincipal,
) -> CompletionRequest:
    """Resolve the provider batch request under the submitter's principal, funding and model policy."""
    principal_token = current_auth_principal.set(batch_principal)
    try:
        with (
            budget_context_scope(budget_context),
            runtime_model_policy_overlay_scope(
                model_policy_overlay,
                principal=batch_principal,
            ),
        ):
            return await resolved_provider_batch_request(request, tenant_id)
    finally:
        current_auth_principal.reset(principal_token)


async def _release_unclaimed_provider_batch_attempt(
    attempt: ProviderDispatchAttempt, *, job_id: str, tenant_id: str, charge_plan: ProviderChargePlan, model: str
) -> None:
    """Release the admitted hold of a submission whose processing claim was lost before the provider call."""
    await _record_unsent_provider_batch_attempt(
        attempt,
        tenant_id=tenant_id,
        charge_plan=charge_plan,
        model=model,
        provider_started=False,
        error_type=BatchJobClaimLost.__name__,
    )
    logger.info(
        "Stopping provider batch submission because its processing claim was lost",
        event="provider_batch.submission_claim_lost",
        data={"job_id": job_id, "tenant_id": tenant_id},
    )


async def _cancel_unrecorded_provider_batch(
    *,
    job_id: str,
    tenant_id: str,
    submission: ProviderBatchSubmission,
    credential_params: Mapping[str, Any],
) -> None:
    """Best-effort cancel of a provider batch the job row could not record as submitted."""
    current = await get_status(job_id)
    current_status = current.get("status") if current else None
    with contextlib.suppress(Exception):
        await cancel_provider_batch(
            provider_metadata=submission.provider_metadata,
            credential_params=credential_params,
        )
    logger.warning(
        "Provider batch was accepted but job did not move to submitted",
        event="provider_batch.submission_checkpoint_failed",
        data={"job_id": job_id, "tenant_id": tenant_id, "current_status": current_status},
    )


async def _leave_unknown_provider_submission(
    exc: Exception,
    *,
    job_id: str,
    tenant_id: str,
    submission: ProviderBatchSubmission | None,
    credential_params: Mapping[str, Any] | None,
) -> None:
    """Best-effort cancel a submission whose outcome is unknown; the claim stays for lease recovery."""
    if submission is not None and credential_params is not None:
        with contextlib.suppress(Exception):
            await cancel_provider_batch(
                provider_metadata=submission.provider_metadata,
                credential_params=credential_params,
            )
    logger.error(
        "Provider submission outcome is unknown; leaving the claim for lease recovery",
        event="provider_batch.submission_outcome_unknown",
        data={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        exc_info=exc,
    )
    # The admitted hold stays: funder recovery parks the dispatched
    # attempt as unknown until a recovered batch settles it.


async def process_provider_batch_submission(
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str | None,
    user_id: str | None,
) -> None:
    """Admit, then submit, a queued completion job to a provider Batch API and release local ownership."""
    require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
    tenant_id = require_trimmed_str(tenant_id, "tenant_id")
    ownership = await mark_processing(job_id)
    if ownership is None:
        logger.info(
            "Skipping provider batch submission because job is not queued",
            data={"job_id": job_id, "tenant_id": tenant_id},
        )
        return
    request: CompletionRequest | None = None
    charge_plan: ProviderChargePlan | None = None
    attempt: ProviderDispatchAttempt | None = None
    credential_params: Mapping[str, Any] | None = None
    submission_started = False
    submission: ProviderBatchSubmission | None = None
    try:
        model_policy_overlay = require_runtime_model_policy_overlay(request_payload, owner="provider batch job")
        budget_context = require_runtime_budget_context(request_payload, owner="provider batch job")
        runtime_scope_snapshot = require_runtime_scope_snapshot(request_payload, owner="provider batch job")
        owner_user_id = require_trimmed_str(user_id, "user_id")
        pending_items = await get_pending_items(job_id)
        if not pending_items:
            await mark_failed(ownership, "Provider batch has no pending items to submit")
            return
        payload = dict(request_payload)
        payload["items"] = [item.data for item in pending_items]
        request = _completion_request_with_fallback_item(None, payload)
        requested_model = request_model(request)
        batch_principal = build_internal_proxy_principal(
            tenant_id=tenant_id,
            user_id=owner_user_id,
            runtime_budget_context=budget_context,
            runtime_scope_snapshot=runtime_scope_snapshot,
        )
        request = await _resolve_provider_batch_request_as(
            request,
            tenant_id=tenant_id,
            budget_context=budget_context,
            model_policy_overlay=model_policy_overlay,
            batch_principal=batch_principal,
        )
        model = request_model(request)
        provider = validate_provider_batch_model(model)
        credentials = await resolve_tenant_litellm_credentials(tenant_id, model)
        credential_params = credentials.params
        charge_plan = await capture_provider_charge_plan(
            model=model,
            operation="chat_completion",
            credentials=credentials,
            effective_at=utc_now_aware(),
            request_dimensions={"service_tier": _provider_batch_service_tier(provider) or "default"},
            tenant_id=tenant_id,
        )
        attempt = await _admit_provider_batch_attempt(
            ownership=ownership,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            requested_model=requested_model,
            request=request,
            charge_plan=charge_plan,
        )
        checkpointed = await checkpoint_provider_batch_submission_intent(
            ownership,
            provider=provider,
            model=model,
            item_count=len(pending_items),
            request_digest=hashlib.sha256(request.model_dump_json().encode("utf-8")).hexdigest(),
            execution_charge_plan=_serialize_provider_charge_plan(charge_plan),
            dispatch_attempt={"attempt_id": attempt.attempt_id, "usage_event_key": attempt.usage_event_key},
        )
        if not checkpointed:
            await _release_unclaimed_provider_batch_attempt(
                attempt, job_id=job_id, tenant_id=tenant_id, charge_plan=charge_plan, model=model
            )
            return
        submission_started = True
        with runtime_model_policy_overlay_scope(model_policy_overlay, principal=batch_principal):
            submission = await submit_provider_batch(
                job_id=job_id,
                request=request,
                credential_params=credential_params,
            )
        submitted = await mark_provider_batch_submitted(ownership, submission.provider_metadata)
        if not submitted:
            await _cancel_unrecorded_provider_batch(
                job_id=job_id, tenant_id=tenant_id, submission=submission, credential_params=credential_params
            )
            return
        logger.info(
            "Submitted provider batch job",
            event="provider_batch.submitted",
            data={
                "job_id": job_id,
                "tenant_id": tenant_id,
                "provider": submission.provider_metadata.get("provider"),
                "provider_batch_id": submission.provider_metadata.get("provider_batch_id"),
            },
        )
    except (ProviderBatchNotAcceptedError, ProviderRequestNotSent) as exc:
        logger.warning(
            "Batch submission ended without provider acceptance",
            event="provider_batch.submission_rejected",
            data={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        await _record_unsent_provider_batch_attempt_if_admitted(
            attempt,
            tenant_id=tenant_id,
            charge_plan=charge_plan,
            request=request,
            provider_started=isinstance(exc, ProviderBatchNotAcceptedError),
            error_type=type(exc).__name__,
        )
        if await mark_failed(ownership, str(exc)):
            webhook_request = _completion_request_with_fallback_item(request, request_payload)
            await webhooks.deliver_batch_webhook(
                job_id=job_id,
                request=webhook_request,
                status="failed",
                tenant_id=tenant_id,
            )
    except Exception as exc:
        if submission_started:
            await _leave_unknown_provider_submission(
                exc, job_id=job_id, tenant_id=tenant_id, submission=submission, credential_params=credential_params
            )
            return
        logger.error(
            "Provider batch submission failed",
            event="provider_batch.submission_failed",
            data={"job_id": job_id, "tenant_id": tenant_id, "error": redact_text(str(exc), max_chars=500)},
            exc_info=True,
        )
        await _record_unsent_provider_batch_attempt_if_admitted(
            attempt,
            tenant_id=tenant_id,
            charge_plan=charge_plan,
            request=request,
            provider_started=False,
            error_type=type(exc).__name__,
        )
        if await mark_failed(ownership, str(exc)):
            await _deliver_batch_webhook_quietly(job_id, request, request_payload, "failed", tenant_id)


async def poll_submitted_provider_batch_job(
    ownership: ProviderPollOwnership,
    request_payload: dict[str, Any],
    metadata: dict[str, Any],
    tenant_id: str | None,
    owner_user_id: str | None,
    job_created_at: datetime | None = None,
) -> None:
    """Poll one claimed provider job while renewing and fencing its ownership."""
    lease_closed = False
    try:
        lease_closed = await run_with_provider_poll_lease(
            _poll_owned_provider_batch_job(
                ownership=ownership,
                request_payload=request_payload,
                metadata=metadata,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                job_created_at=job_created_at,
            ),
            ownership,
        )
    except BatchJobClaimLost:
        logger.info(
            "Stopping provider batch polling because its claim was lost",
            data={"job_id": ownership.job_id, "tenant_id": tenant_id},
        )
    finally:
        if not lease_closed:
            with contextlib.suppress(Exception):
                await release_provider_poll_lease(ownership)


async def _poll_owned_provider_batch_job(
    *,
    ownership: ProviderPollOwnership,
    request_payload: dict[str, Any],
    metadata: dict[str, Any],
    tenant_id: str | None,
    owner_user_id: str | None,
    job_created_at: datetime | None,
) -> bool:
    """Run one provider poll attempt; return whether it closed or released the lease."""
    job_id = ownership.job_id
    provider_metadata = metadata.get("provider_batch") if isinstance(metadata.get("provider_batch"), dict) else {}
    if not provider_metadata:
        return await fail_provider_batch_poll(ownership, "Provider batch metadata is missing")

    try:
        request = _completion_request_with_fallback_item(None, request_payload)
    except Exception as exc:
        logger.error(
            "Submitted provider batch has an invalid durable request",
            exc_info=True,
            data={"job_id": job_id, "tenant_id": tenant_id, "error": redact_text(str(exc), max_chars=500)},
            event="provider_batch.durable_request_invalid",
        )
        return await fail_provider_batch_poll(ownership, str(exc))

    try:
        poll_result = await poll_provider_batch(
            request=request,
            provider_metadata=provider_metadata,
            credential_params=await captured_provider_batch_credentials(
                tenant_id=tenant_id, provider_metadata=provider_metadata
            ),
        )
        if isinstance(poll_result, ProviderBatchPending):
            return await release_provider_poll_lease(ownership, poll_result.provider_metadata)
        merged_metadata = {**provider_metadata, **poll_result.provider_metadata}
        if not await verify_provider_poll_ownership(ownership):
            raise BatchJobClaimLost(f"Provider poll claim lost before accounting for batch job {job_id}")
        if isinstance(poll_result, ProviderBatchCompleted):
            expected_count = _provider_batch_item_count(merged_metadata)
            if expected_count is None or expected_count <= 0:
                raise ProviderBatchError(f"Provider batch {job_id} has no exact checkpointed item count")
            _validate_provider_item_results(job_id, poll_result.item_results, expected_count)
            accounting_retry = await _record_provider_batch_spend_or_release_for_retry(
                ownership=ownership,
                request=request,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                provider_metadata=merged_metadata,
                item_results=poll_result.item_results,
                billable_results_complete=True,
                job_created_at=job_created_at,
                success=True,
            )
            if accounting_retry is not None:
                return accounting_retry
            try:
                require_runtime_scope_snapshot(metadata, owner="provider batch job")
            except ValueError:
                failed = await fail_provider_batch_poll(
                    ownership,
                    "Legacy provider batch has no runtime scope snapshot and cannot safely deliver results",
                    poll_result.provider_metadata,
                    poll_result.item_results,
                )
                if failed:
                    await webhooks.deliver_batch_webhook(
                        job_id=job_id, request=request, status="failed", tenant_id=tenant_id
                    )
                return failed
            completed = await complete_provider_batch_poll(
                ownership,
                poll_result.provider_metadata,
                poll_result.item_results,
            )
            if completed:
                await webhooks.deliver_batch_webhook(
                    job_id=job_id, request=request, status="completed", tenant_id=tenant_id
                )
            return completed
        if isinstance(poll_result, ProviderBatchCancelled):
            accounting_retry = await _record_provider_batch_spend_or_release_for_retry(
                ownership=ownership,
                request=request,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                provider_metadata=merged_metadata,
                item_results=poll_result.item_results,
                billable_results_complete=poll_result.billable_results_complete,
                job_created_at=job_created_at,
                success=False,
            )
            if accounting_retry is not None:
                return accounting_retry
            cancelled = await cancel_provider_batch_poll(
                ownership,
                poll_result.error,
                poll_result.provider_metadata,
            )
            if cancelled:
                await webhooks.deliver_batch_webhook(
                    job_id=job_id, request=request, status="cancelled", tenant_id=tenant_id
                )
            return cancelled
        if isinstance(poll_result, ProviderBatchFailed):
            accounting_retry = await _record_provider_batch_spend_or_release_for_retry(
                ownership=ownership,
                request=request,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                provider_metadata=merged_metadata,
                item_results=poll_result.item_results,
                billable_results_complete=poll_result.billable_results_complete,
                job_created_at=job_created_at,
                success=False,
            )
            if accounting_retry is not None:
                return accounting_retry
            failed = await fail_provider_batch_poll(
                ownership,
                poll_result.error,
                poll_result.provider_metadata,
                poll_result.item_results,
            )
            if failed:
                await webhooks.deliver_batch_webhook(
                    job_id=job_id, request=request, status="failed", tenant_id=tenant_id
                )
            return failed
        assert_never(poll_result)
    except BatchJobClaimLost:
        raise
    except asyncio.CancelledError:
        raise
    except ProviderBatchCredentialUnavailableError as exc:
        logger.error(
            f"Provider batch {job_id} cannot be polled: its captured credential is unavailable; releasing for retry",
            event="provider_batch.captured_credential_unavailable",
            data={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        return await release_provider_poll_lease(ownership)
    except ProviderBatchError as exc:
        logger.error(
            "Provider batch polling evidence is incomplete; releasing for retry",
            exc_info=True,
            data={"job_id": job_id, "tenant_id": tenant_id, "error": redact_text(str(exc), max_chars=500)},
            event="provider_batch.poll_evidence_incomplete",
        )
        return await release_provider_poll_lease(ownership)
    except Exception as exc:
        logger.error(
            "Provider batch polling failed transiently; releasing for retry",
            exc_info=True,
            data={"job_id": job_id, "tenant_id": tenant_id, "error": redact_text(str(exc), max_chars=500)},
            event="provider_batch.poll_failed_transient",
        )
        return await release_provider_poll_lease(ownership)


async def _heartbeat_processing_lease(
    *,
    ownership: BatchJobOwnership,
    role: str,
    stop_event: asyncio.Event,
    protected_task: asyncio.Task[Any],
    interval_seconds: float | None = None,
) -> None:
    """Keep a claim alive and stop its work as soon as ownership is lost."""
    try:
        lost = await monitor_job_lease(
            ownership,
            refresh_processing_lease,
            label="Processing",
            interval_seconds=async_job_payloads.ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS
            if interval_seconds is None
            else interval_seconds,
            stop=stop_event,
        )
        if lost is None or stop_event.is_set():
            return
        # A terminal write can retire our claim just before the producer finishes its own cleanup.
        async with asyncio.timeout(max(0, lost.monotonic_deadline - time.monotonic())):
            finished = await processing_attempt_finished(lost)
        if finished:
            return
    except BatchJobClaimLost:
        pass
    except Exception as exc:  # noqa: BLE001 - diagnosis cannot extend an expired claim
        logger.warning(
            f"Could not verify terminal status after background {role} claim loss",
            exc_info=True,
            event="batch_job_processing_claim_status_unavailable",
            data={"job_id": ownership.job_id, "error_type": type(exc).__name__},
        )
    if not stop_event.is_set():
        protected_task.cancel()


def _start_processing_lease_heartbeat(
    *,
    ownership: BatchJobOwnership,
    role: str,
    stop_event: asyncio.Event,
) -> asyncio.Task[None]:
    protected_task = asyncio.current_task()
    if protected_task is None:
        raise RuntimeError("Processing lease heartbeat requires an active task")
    return asyncio.create_task(
        _heartbeat_processing_lease(
            ownership=ownership,
            role=role,
            stop_event=stop_event,
            protected_task=protected_task,
        ),
        name=f"batch_job_heartbeat_{ownership.job_id}",
    )


async def _finalize_kb_ingest_job(ownership: BatchJobOwnership) -> tuple[int, int]:
    job_id = ownership.job_id
    status_counts = await count_item_statuses(job_id)
    total = sum(status_counts.values())
    errors = int(status_counts.get("failed", 0))
    completed = int(status_counts.get("completed", 0))
    if total and errors == total:
        await mark_failed(ownership, f"All {errors} items failed")
    else:
        await mark_completed(ownership)
    return completed, errors


async def _kb_job_budget_context(
    *, job_id: str, operation: str, request_payload: dict[str, Any]
) -> tuple[BudgetContext, RuntimeScopeSnapshot | None, str]:
    """Restore the verified funding and scope snapshots, never the worker's ambient context."""
    job = await get_status(job_id)
    if job is None:
        raise ValueError("KB job is missing")
    metadata = job["metadata"]
    if metadata["operation"] != operation or metadata["config"]["kb_id"] != request_payload.get("kb_id"):
        raise ValueError("KB job metadata does not match the requested operation")
    try:
        budget_context = BudgetContext.model_validate(metadata.get("budget_context"))
    except ValidationError as exc:
        raise ValueError("KB job has no valid trusted funding context") from exc
    runtime_scope_snapshot = require_runtime_scope_snapshot(metadata, owner=f"{operation} job")
    if (
        "runtime_scope_snapshot" in request_payload
        and request_payload["runtime_scope_snapshot"] != metadata["runtime_scope_snapshot"]
    ):
        raise ValueError("KB job request runtime_scope_snapshot conflicts with job metadata")
    user_id = require_trimmed_str(job.get("created_by_user_id"), "user_id")
    return budget_context, runtime_scope_snapshot, user_id


async def process_kb_ingest_job(
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str,
) -> None:
    """Process a KB document ingestion batch job.

    Each batch_job_item contains an s3_key to ingest into a KB.
    Downloads from S3, chunks, embeds, and stores in pgvector.
    """

    set_current_tenant(tenant_id)
    set_tenant_context(tenant_id)
    ownership = await mark_processing(job_id)
    if ownership is None:
        logger.info(
            "Skipping KB ingest job because job is not queued",
            data={"job_id": job_id, "tenant_id": tenant_id},
        )
        return
    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(ownership=ownership, role="kb_ingest", stop_event=heartbeat_stop)
    principal_token = None

    try:
        context, runtime_scope_snapshot, user_id = await _kb_job_budget_context(
            job_id=job_id, operation="kb_ingest", request_payload=request_payload
        )
        principal_token = current_auth_principal.set(
            build_internal_proxy_principal(
                tenant_id=tenant_id,
                user_id=user_id,
                runtime_budget_context=context,
                runtime_scope_snapshot=runtime_scope_snapshot,
            )
        )
        with budget_context_scope(context):
            kb_id = request_payload.get("kb_id")
            if not kb_id:
                await mark_failed(ownership, "Missing kb_id in job payload")
                return

            kb = await KnowledgeBase.load_from_database(kb_id, include_unavailable=True, include_empty=True)
            if not kb:
                await mark_failed(ownership, f"Knowledge base '{kb_id}' not found")
                return

            if not kb._initialized:
                await kb.initialize()

            processed_any = False
            while True:
                pending_items = await get_pending_items(job_id, limit=KB_INGEST_FETCH_LIMIT)
                if not pending_items:
                    if processed_any:
                        break
                    status_counts = await count_item_statuses(job_id)
                    if status_counts:
                        completed, errors = await _finalize_kb_ingest_job(ownership)
                        logger.info(f"KB ingest job {job_id}: {completed} ingested, {errors} errors")
                        return
                    await mark_failed(ownership, "KB ingest job has no item checkpoints to process")
                    return
                source_records = await _begin_kb_source_records(kb, pending_items, ownership)
                pending_sources = [
                    (
                        item.index,
                        source_records[item.index].object_key
                        if item.index in source_records
                        else item.data.get("s3_key"),
                    )
                    for item in pending_items
                ]

                page_results: list[dict[str, Any]] = []
                source_failures: list[SourceProcessingFailure] = []
                for idx, s3_key in pending_sources:
                    record, source_failure = await _ingest_kb_source(
                        kb, idx, s3_key, source_records=source_records, ownership=ownership
                    )
                    if source_failure is not None:
                        source_failures.append(source_failure)
                    page_results.append(record)
                    processed_any = True
                    refreshed = await refresh_processing_lease(ownership)
                    if refreshed is None:
                        logger.info(
                            "Stopping KB ingest job because the processing lease is no longer active",
                            data={"job_id": job_id, "tenant_id": tenant_id},
                        )
                        return
                    ownership = refreshed
                if source_failures:
                    await fail_source_processing(
                        kb_id=uuid.UUID(kb.id), failures=source_failures, job_ownership=ownership
                    )
                await save_results(ownership, page_results)

            completed, errors = await _finalize_kb_ingest_job(ownership)
            logger.info(f"KB ingest job {job_id}: {completed} ingested, {errors} errors")
    except BatchJobClaimLost:
        return
    except Exception as exc:
        await mark_failed(ownership, str(exc))
        raise
    finally:
        if principal_token is not None:
            current_auth_principal.reset(principal_token)
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


async def process_kb_index_job(*, job_id: str, request_payload: dict[str, Any], tenant_id: str, operation: str) -> None:
    """Claim one durable KB index job and delegate it to the knowledge domain service."""

    runner = {
        "kb_refresh": refresh.process_kb_refresh_job,
        "kb_reindex": refresh.process_kb_reindex_job,
    }[operation]
    set_current_tenant(tenant_id)
    set_tenant_context(tenant_id)
    ownership = await mark_processing(job_id)
    if ownership is None:
        logger.info(f"Skipping {operation} job because it is no longer queued", data={"job_id": job_id})
        return
    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(ownership=ownership, role=operation, stop_event=heartbeat_stop)
    principal_token = None
    try:
        context, runtime_scope_snapshot, user_id = await _kb_job_budget_context(
            job_id=job_id, operation=operation, request_payload=request_payload
        )
        principal_token = current_auth_principal.set(
            build_internal_proxy_principal(
                tenant_id=tenant_id,
                user_id=user_id,
                runtime_budget_context=context,
                runtime_scope_snapshot=runtime_scope_snapshot,
            )
        )
        with budget_context_scope(context):
            await runner(ownership=ownership, request_payload=request_payload, tenant_id=tenant_id)
    except BatchJobClaimLost:
        return
    except Exception as exc:
        await mark_failed(ownership, str(exc))
        raise
    finally:
        if principal_token is not None:
            current_auth_principal.reset(principal_token)
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


__all__ = [
    "process_batch_job",
    "process_provider_batch_submission",
    "poll_submitted_provider_batch_job",
    "process_kb_ingest_job",
    "process_kb_index_job",
]
