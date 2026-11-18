# pyright: reportArgumentType=false
"""
Batch job processor.

Handles background processing of batch jobs submitted via the API.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
import contextlib
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import hmac
import json
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, assert_never
import uuid

import aiohttp
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from framework.agents._models import resolve_sub_agent_tool_overrides
from framework.batch.background_follow_up import (
    BACKGROUND_FOLLOW_UP_OPERATION,
    background_result_extra_metadata,
    background_result_output_data,
    build_background_completion_follow_up_payload,
    enqueue_cancelled_child_notice_in_session,
    is_cancelled_background_result,
)
from framework.batch.job_store import (
    BatchJobClaimLost,
    BatchJobOwnership,
    ProviderPollOwnership,
    RetryProcessingOutcome,
    cancel_provider_batch_poll,
    checkpoint_provider_batch_submission_intent,
    complete_provider_batch_poll,
    count_item_statuses,
    defer_processing_job,
    fail_provider_batch_poll,
    get_pending_items,
    get_status,
    is_terminal_async_job_status,
    job_claim_scope,
    lock_processing_claim_in_session,
    mark_async_job_terminal_in_session,
    mark_cancelled,
    mark_completed,
    mark_failed,
    mark_processing,
    mark_provider_batch_submitted,
    refresh_processing_lease,
    release_provider_poll_lease,
    retry_processing_job,
    run_with_processing_lease,
    run_with_provider_poll_lease,
    save_results,
    verify_provider_poll_ownership,
)
from framework.batch.models import CompletionRequest
from framework.batch.provider_batches import (
    ProviderBatchCancelled,
    ProviderBatchCompleted,
    ProviderBatchCredentialUnavailableError,
    ProviderBatchError,
    ProviderBatchFailed,
    ProviderBatchNotAcceptedError,
    ProviderBatchPending,
    ProviderBatchSubmission,
    build_provider_batch_work_items,
    cancel_provider_batch,
    canonical_provider_batch_model_id,
    captured_provider_batch_credentials,
    poll_provider_batch,
    request_model,
    resolved_provider_batch_request,
    submit_provider_batch,
    validate_provider_batch_model,
)
from framework.batch.subtree_cancellation import (
    SUBTREE_CANCELLATION_OPERATION,
    enqueue_subtree_cancellation_job_in_session,
    process_subtree_cancellation_job,
    schedule_subtree_cancellation,
)
from framework.billing.execution_charges import BillableLineItem, ExecutionCharge
from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt, load_provider_dispatch_attempt
from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry, price_provider_rate_card
from framework.billing.provider_receipts import (
    InvalidProviderCostReceiptError,
    ProviderCostReceipt,
    xai_batch_cost_receipt,
)
from framework.budget.context import BudgetContext, budget_context_scope
from framework.cancellation import OperationCancelled, cancelled_outcome, deregister_call, register_call
from framework.context.tool_context import (
    apply_tool_approval_policy,
    build_internal_proxy_principal,
    clear_context,
    current_auth_principal,
    get_user_id,
    set_agent_name,
    set_full_context,
    set_tenant_context,
)
from framework.database.base import ConversationData
from framework.database.connection import (
    get_current_tenant,
    get_database,
    set_current_tenant,
    validate_tenant_name,
)
from framework.evals.context import optional_eval_environment_scope
from framework.exceptions import ToolExecutionError
from framework.execution.delegation_events import (
    DelegationParked,
    DelegationResumeState,
    DelegationResumeUnavailable,
    delegation_resume_scope,
)
from framework.execution.model_policy_snapshot import (
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from framework.execution.runtime_budget_snapshot import require_runtime_budget_context
from framework.execution.runtime_context import RuntimeContext
from framework.execution.runtime_partition import bound_scope_partition
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot, require_runtime_scope_snapshot
from framework.knowledge.scope_policy import KnowledgeBaseScopeProjection
from framework.knowledge.sources.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    assert_url_fetch_allowed,
)
from framework.llm._prompt_cache import _cache_write_quantities_for_pricing
from framework.llm.litellm_service import (
    PROVIDER_BATCH_DISPATCH_OPERATION,
    ProviderChargePlan,
    _captured_rate_card_dimensions,
    _extract_cache_tokens,
    arm_provider_dispatch_accounting,
    capture_provider_charge_plan,
    record_provider_attempt_failure,
    require_provider_execution_accounting,
)
from framework.llm.model_registry import normalize_supported_model_id
from framework.llm.reasoning import ReasoningConfig
from framework.llm.task_executor import execute_operation
from framework.llm.usage_helpers import usage_details, usage_field, usage_int
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalConfig
from framework.models.enums import ExecutionType
from framework.models.executable import (
    USER_INTERACTION_EVENT_TYPES,
    USER_INTERACTION_WAIT_START_EVENTS,
    USER_INTERACTION_WAIT_TERMINAL_EVENTS,
    Event,
    EventType,
    ExecutionContext,
    reserve_owned_seq_block,
)
from framework.observability.llm_stream_diagnostics import summarize_llm_stream_diagnostics
from framework.observability.metrics import safe_increment
from framework.security.redaction import error_payload_from_exception, redact_text, redact_value
from framework.services.access_control_service import verify_conversation_access
from framework.services.child_message_wake_jobs import CHILD_MESSAGE_WAKE_OPERATION, process_child_message_wake_job
from framework.services.conversation_root_turn_service import detached_root_turn
from framework.services.conversation_service import ConversationService
from framework.services.executable_approval import (
    approval_terminal_event_from_event,
    handle_executable_approval_workflow,
)
from framework.services.execution_contract import (
    TERMINAL_DETAIL_KEYS,
    TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
    TERMINAL_OUTCOME_INCOMPLETE,
    build_execution_part_id,
    execution_status_for_terminal_outcome,
    terminal_outcome_from_metadata,
)
from framework.services.execution_guard import execution_guard, execution_start_guard
from framework.services.execution_service import ExecutionService
from framework.services.goal_background_run_guard import GoalBackgroundRunInFlightError
from framework.services.goal_progress_jobs import GOAL_PROGRESS_FOLLOW_UP_OPERATION
from framework.services.internal_service_credentials import get_internal_api_token
from framework.services.outbox_handlers import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from framework.services.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply
from framework.services.tenant_llm_service import resolve_tenant_litellm_credentials
from framework.streaming.conversation_stream_notifications import notify_conversation_stream_changed
from framework.tools.auth import validate_tool_execution_policy
from framework.tools.clean_validation import (
    parse_tool_input_to_args,
    validate_pydantic_arguments_preserving_explicit_nulls,
)
from framework.tools.result_serialization import sub_agent_result_for_parent, tool_result_artifact_ids
from framework.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from framework.tools.tool import get_full_tool_result
from framework.utils.datetime_utils import utc_now_aware, utc_now_naive
from framework.utils.validation import require_non_empty_str

if TYPE_CHECKING:
    from framework.services.goal_wake import WakeResult

logger = get_logger()
_GOAL_CHECK_NOW_DEFER_SECONDS = 10.0
BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS = 900.0
BACKGROUND_JOB_DEFER_SECONDS = 2.0
ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS = 30.0
BATCH_COMPLETION_CHUNK_SIZE = 100
_APPROVAL_INTERACTION_EVENT_TYPES = frozenset(
    {
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_APPROVED,
        EventType.APPROVAL_DENIED,
        EventType.APPROVAL_TIMEOUT,
        EventType.APPROVAL_CANCELLED,
        EventType.APPROVAL_ESCALATED,
        EventType.APPROVAL_PENDING,
    }
)
KB_INGEST_FETCH_LIMIT = 100
# Hard cap on how long a single batch chunk may run before we abort the
# job. The lease-recovery sweep at `recover_stale_batch_jobs` requeues
# jobs whose typed lease expires, but that only frees
# the database row — the worker thread is still awaiting the hung
# `execute_operation` call. Bounding the per-chunk wait here unblocks
# the worker so it can pick up other queued jobs while the recovery
# sweep handles the requeue. 1800s aligns with the stale-lease window.
BATCH_CHUNK_TIMEOUT_SECONDS = 1800.0
WEBHOOK_TIMEOUT_SECONDS = 10.0
_WEBHOOK_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_PROVIDER_BATCH_SERVICE_TIER_PROVIDERS = frozenset({"anthropic", "google", "openai", "xai"})
_PROVIDER_CHARGE_PLAN_METADATA_KEY = "agentflow_execution_charge_plan"


def _serialize_provider_charge_plan(charge_plan: ProviderChargePlan) -> dict[str, Any]:
    rate_card = charge_plan.rate_card
    return {
        "schema": "agentflow.provider_charge_plan.v1",
        "installation_id": charge_plan.installation_id,
        "billing_scope_id": charge_plan.billing_scope_id,
        "credential_version_id": charge_plan.credential_version_id,
        "provider": charge_plan.provider,
        "operation": charge_plan.operation,
        "effective_at": charge_plan.effective_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
        "request_dimensions": dict(charge_plan.request_dimensions),
        "rate_card": (
            {
                "rate_card_id": rate_card.rate_card_id,
                "digest": rate_card.digest,
                **rate_card.canonical_payload(),
            }
            if rate_card is not None
            else None
        ),
    }


def _deserialize_provider_charge_plan(provider_metadata: dict[str, Any]) -> ProviderChargePlan:
    payload = provider_metadata.get(_PROVIDER_CHARGE_PLAN_METADATA_KEY)
    if payload is None and isinstance(provider_metadata.get("submission"), dict):
        payload = provider_metadata["submission"].get(_PROVIDER_CHARGE_PLAN_METADATA_KEY)
    if not isinstance(payload, dict) or payload.get("schema") != "agentflow.provider_charge_plan.v1":
        raise ProviderBatchError("Provider batch is missing its request-time execution charge plan")

    def required_string(name: str) -> str:
        value = payload.get(name)
        if type(value) is not str or not value or value != value.strip():
            raise ProviderBatchError(f"Provider batch execution charge plan has invalid {name}")
        return value

    try:
        effective_at = datetime.fromisoformat(required_string("effective_at"))
    except ValueError as exc:
        raise ProviderBatchError("Provider batch execution charge plan has invalid effective_at") from exc
    if effective_at.tzinfo is None or effective_at.utcoffset() is None:
        raise ProviderBatchError("Provider batch execution charge plan effective_at must be timezone-aware")
    request_dimensions = payload.get("request_dimensions")
    if not isinstance(request_dimensions, dict) or any(
        type(key) is not str or type(value) is not str or not key or not value
        for key, value in request_dimensions.items()
    ):
        raise ProviderBatchError("Provider batch execution charge plan has invalid request_dimensions")

    rate_card_payload = payload.get("rate_card")
    rate_card: ProviderRateCard | None = None
    if rate_card_payload is not None:
        if (
            not isinstance(rate_card_payload, dict)
            or rate_card_payload.get("schema") != "agentflow.provider_rate_card.v1"
        ):
            raise ProviderBatchError("Provider batch execution charge plan has an invalid rate card")
        raw_entries = rate_card_payload.get("entries")
        if not isinstance(raw_entries, list):
            raise ProviderBatchError("Provider batch execution charge plan rate card has invalid entries")
        try:
            entries = tuple(
                ProviderRateEntry(
                    model=entry["model"],
                    operation=entry["operation"],
                    meter=entry["meter"],
                    unit=entry["unit"],
                    unit_size=Decimal(entry["unit_size"]),
                    unit_price=Decimal(entry["unit_price"]),
                    dimensions=entry["dimensions"],
                )
                for entry in raw_entries
                if isinstance(entry, dict)
            )
            if len(entries) != len(raw_entries):
                raise ValueError("invalid rate entry")
            rate_card = ProviderRateCard(
                rate_card_id=rate_card_payload["rate_card_id"],
                billing_scope_id=rate_card_payload.get("billing_scope_id"),
                provider=rate_card_payload["provider"],
                source=rate_card_payload["source"],
                source_version=rate_card_payload["source_version"],
                currency=rate_card_payload["currency"],
                effective_from=datetime.fromisoformat(rate_card_payload["effective_from"]),
                entries=entries,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderBatchError("Provider batch execution charge plan has a malformed rate card") from exc
        if rate_card.digest != rate_card_payload.get("digest"):
            raise ProviderBatchError("Provider batch execution charge plan rate card digest does not match")

    charge_plan = ProviderChargePlan(
        installation_id=required_string("installation_id") if payload.get("installation_id") is not None else None,
        billing_scope_id=required_string("billing_scope_id"),
        credential_version_id=required_string("credential_version_id"),
        provider=required_string("provider"),
        operation=required_string("operation"),
        effective_at=effective_at,
        request_dimensions=request_dimensions,
        rate_card=rate_card,
    )
    if rate_card is not None and (
        rate_card.provider != charge_plan.provider
        or rate_card.billing_scope_id not in {None, charge_plan.billing_scope_id}
    ):
        raise ProviderBatchError("Provider batch execution charge plan rate card identity does not match")
    return charge_plan


async def _provider_batch_dispatch_attempt(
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


def _batch_usage_reasoning_tokens(usage: Any) -> int:
    if usage_field(usage, "reasoning_tokens") is not None:
        return usage_int(usage, "reasoning_tokens")
    for details_name in ("completion_tokens_details", "output_tokens_details"):
        details = usage_details(usage, details_name)
        if details is not None and usage_field(details, "reasoning_tokens") is not None:
            return usage_int(details, "reasoning_tokens")
    return 0


def _provider_batch_usage_items(
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    usage_items = []
    for result in item_results:
        if not isinstance(result, dict):
            continue
        usage = result.get("usage")
        if isinstance(usage, dict):
            usage_items.append(
                {
                    "usage": usage,
                    "provider_model": result.get("provider_model"),
                }
            )
    if usage_items:
        return usage_items, "item_results"
    if isinstance(provider_metadata.get("usage"), dict):
        usage_item = {"usage": provider_metadata["usage"], "provider_model": provider_metadata.get("provider_model")}
        return [usage_item], "provider_metadata"
    return [], "missing"


def _batch_usage_tokens(usage: dict[str, Any]) -> dict[str, int]:
    cache_usage = _extract_cache_tokens(usage)
    cache_read, cache_create = cache_usage
    return {
        "input_tokens": usage_int(usage, "prompt_tokens", "input_tokens"),
        "output_tokens": usage_int(usage, "completion_tokens", "output_tokens"),
        "cached_tokens": cache_read,
        "cache_write_tokens": cache_create,
        "cache_write_5m_tokens": cache_usage.cache_write_5m_tokens,
        "cache_write_1h_tokens": cache_usage.cache_write_1h_tokens,
        "cache_write_ttl_breakdown_present": int(cache_usage.ttl_breakdown_present),
        "reasoning_tokens": _batch_usage_reasoning_tokens(usage),
    }


def _provider_batch_usage_totals(usage_items: list[dict[str, Any]]) -> dict[str, int] | None:
    totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
    }
    for item in usage_items:
        usage = item["usage"]
        usage_tokens = _batch_usage_tokens(usage)
        for key in totals:
            totals[key] += usage_tokens[key]
    return totals if usage_items else None


def _provider_batch_service_tier(provider: str) -> str | None:
    return "batch" if provider in _PROVIDER_BATCH_SERVICE_TIER_PROVIDERS else None


def _provider_batch_item_model(
    item: dict[str, Any],
    *,
    fallback_model: str,
    provider: str,
    allowed_models: set[str],
) -> tuple[str, str | None]:
    provider_model = item.get("provider_model")
    if provider_model is None:
        return fallback_model, None
    return (
        canonical_provider_batch_model_id(
            provider_model,
            provider=provider,
            allowed_models=allowed_models,
        ),
        provider_model if isinstance(provider_model, str) else None,
    )


def _provider_reported_batch_cost_usd(
    provider: str,
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
) -> ProviderCostReceipt | None:
    if provider != "xai":
        return None
    try:
        return xai_batch_cost_receipt(provider_metadata, item_results)
    except InvalidProviderCostReceiptError as exc:
        raise ProviderBatchError(str(exc)) from exc


def _provider_batch_rate_card_breakdown(
    *,
    charge_plan: ProviderChargePlan,
    requested_model: str,
    resolved_model: str | None = None,
    usage_items: list[dict[str, Any]],
) -> dict[str, Any]:
    rate_card = charge_plan.rate_card
    if rate_card is None:
        raise ProviderBatchError("Provider batch rate-card pricing requires a captured rate card")
    charges: list[ExecutionCharge] = []
    provider_models: set[str] = set()
    provider_reported_models: set[str] = set()
    available_models = rate_card.models_for_operation(charge_plan.operation)
    resolved_model = resolved_model or requested_model
    for item in usage_items:
        model, provider_reported_model = _provider_batch_item_model(
            item,
            fallback_model=resolved_model,
            provider=charge_plan.provider,
            allowed_models=available_models,
        )
        provider_models.add(model)
        if provider_reported_model is not None:
            provider_reported_models.add(provider_reported_model)
        if model not in available_models:
            raise ProviderBatchError(
                f"Provider batch returned model {model!r}, which is absent from captured rate card "
                f"{rate_card.rate_card_id!r}"
            )
        usage_tokens = _batch_usage_tokens(item["usage"])
        non_cached_input = max(
            0,
            usage_tokens["input_tokens"] - usage_tokens["cached_tokens"] - usage_tokens["cache_write_tokens"],
        )
        try:
            cache_write_quantities = _cache_write_quantities_for_pricing(
                model,
                cache_write_tokens=usage_tokens["cache_write_tokens"],
                cache_write_5m_tokens=usage_tokens["cache_write_5m_tokens"],
                cache_write_1h_tokens=usage_tokens["cache_write_1h_tokens"],
                ttl_breakdown_present=bool(usage_tokens["cache_write_ttl_breakdown_present"]),
                requested_ttl=charge_plan.requested_cache_write_ttl,
            )
        except ValueError as exc:
            raise ProviderBatchError(str(exc)) from exc
        base_quantities = {
            "input_tokens": Decimal(non_cached_input),
            "output_tokens": Decimal(usage_tokens["output_tokens"]),
            "cached_input_tokens": Decimal(usage_tokens["cached_tokens"]),
        }
        if any(base_quantities.values()) or not usage_tokens["cache_write_tokens"]:
            charges.append(
                price_provider_rate_card(
                    rate_card=rate_card,
                    model=model,
                    operation=charge_plan.operation,
                    request_dimensions=_captured_rate_card_dimensions(
                        charge_plan=charge_plan,
                        model=model,
                        service_tier=_provider_batch_service_tier(charge_plan.provider),
                        billable_input_tokens=usage_tokens["input_tokens"],
                        cache_write_tokens=0,
                        cache_write_ttl=None,
                    ),
                    meter_quantities=base_quantities,
                )
            )
        for cache_ttl, quantity in cache_write_quantities.items():
            if not quantity:
                continue
            charges.append(
                price_provider_rate_card(
                    rate_card=rate_card,
                    model=model,
                    operation=charge_plan.operation,
                    request_dimensions=_captured_rate_card_dimensions(
                        charge_plan=charge_plan,
                        model=model,
                        service_tier=_provider_batch_service_tier(charge_plan.provider),
                        billable_input_tokens=usage_tokens["input_tokens"],
                        cache_write_tokens=quantity,
                        cache_write_ttl=cache_ttl,
                    ),
                    meter_quantities={"cache_write_input_tokens": Decimal(quantity)},
                )
            )

    execution_charge = ExecutionCharge(
        source="rate_card",
        source_reference=rate_card.rate_card_id,
        lines=tuple(line for charge in charges for line in charge.lines),
        total=sum((charge.total for charge in charges), Decimal(0)),
    )

    meter_totals: dict[str, Decimal] = {}
    for line in execution_charge.lines:
        meter_totals[line.meter] = meter_totals.get(line.meter, Decimal(0)) + line.amount

    return {
        "input_cost_usd": meter_totals.get("input_tokens", Decimal(0)),
        "output_cost_usd": meter_totals.get("output_tokens", Decimal(0)),
        "cached_cost_usd": meter_totals.get("cached_input_tokens", Decimal(0)),
        "cache_write_cost_usd": meter_totals.get("cache_write_input_tokens", Decimal(0)),
        "total_cost_usd": execution_charge.total,
        "pricing_version": rate_card.source_version,
        "pricing_basis": {
            "pricing_source": "provider_rate_card",
            "cost_source": "published_rate",
            "rate_card_id": rate_card.rate_card_id,
            "rate_card_source": rate_card.source,
            "rate_card_digest": rate_card.digest,
            "service_tier": _provider_batch_service_tier(charge_plan.provider),
            "batch_cost_computation": "per_item" if len(usage_items) > 1 else "single_item",
            "batch_priced_item_count": len(usage_items),
            "batch_provider_models": sorted(provider_models),
            "batch_provider_reported_models": sorted(provider_reported_models),
        },
        "execution_charge": execution_charge,
    }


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
    charge_plan = _deserialize_provider_charge_plan(provider_metadata)
    if charge_plan.provider != provider:
        raise ProviderBatchError(f"Provider batch {job_id} billing provider does not match its captured charge plan")
    dispatch_attempt = await _provider_batch_dispatch_attempt(job_id, provider_metadata, tenant_id=tenant_id)

    from framework.llm.litellm_service import record_llm_usage_event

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
    budget_context, runtime_scope_snapshot, missing_scope_snapshot = await _provider_batch_usage_context(
        job_id=job_id, tenant_id=tenant_id
    )
    if provider_cost is not None:
        execution_charge = ExecutionCharge(
            source="provider_receipt",
            source_reference=provider_cost.reference or provider_cost.source,
            lines=(
                BillableLineItem(
                    meter="provider_batch_total",
                    quantity=Decimal(1),
                    unit="batch",
                    unit_size=Decimal(1),
                    unit_price=provider_cost.total_cost_usd,
                    amount=provider_cost.total_cost_usd,
                    dimensions={"model": model, "provider": provider, "service_tier": "batch"},
                ),
            ),
            total=provider_cost.total_cost_usd,
        )
        breakdown: dict[str, Any] = {
            "input_cost_usd": Decimal(0),
            "output_cost_usd": Decimal(0),
            "cached_cost_usd": Decimal(0),
            "cache_write_cost_usd": Decimal(0),
            "total_cost_usd": provider_cost.total_cost_usd,
            "pricing_version": f"provider-receipt:{provider_cost.source}",
            "pricing_basis": {
                "request_cost_status": "complete",
                "cost_source": "provider_reported_total",
                "provider_reported_cost_source": provider_cost.source,
                "provider_reported_receipt_reference": provider_cost.reference,
                "service_tier": _provider_batch_service_tier(provider),
                "service_tier_pricing": "provider_reported",
            },
            "execution_charge": execution_charge,
        }
    elif provider_backed_zero_charge:
        provider_batch_id = provider_metadata.get("provider_batch_id")
        if (
            type(provider_batch_id) is not str
            or not provider_batch_id
            or provider_batch_id != provider_batch_id.strip()
        ):
            raise ProviderBatchError(f"Provider batch {job_id} has no exact provider batch id for zero-charge proof")
        execution_charge = ExecutionCharge(
            source="provider_receipt",
            source_reference=provider_batch_id,
            lines=(
                BillableLineItem(
                    meter="provider_batch_total",
                    quantity=Decimal(1),
                    unit="batch",
                    unit_size=Decimal(1),
                    unit_price=Decimal(0),
                    amount=Decimal(0),
                    dimensions={"model": model, "provider": provider, "service_tier": "batch"},
                ),
            ),
            total=Decimal(0),
        )
        breakdown = {
            "input_cost_usd": Decimal(0),
            "output_cost_usd": Decimal(0),
            "cached_cost_usd": Decimal(0),
            "cache_write_cost_usd": Decimal(0),
            "total_cost_usd": Decimal(0),
            "pricing_version": "provider-proof:terminal-results",
            "pricing_basis": {
                "request_cost_status": "complete",
                "cost_source": "provider_zero_charge_proof",
                "provider_cost_basis": "complete_terminal_item_results",
                "provider_cost_scope": "batch",
                "service_tier": _provider_batch_service_tier(provider),
            },
            "execution_charge": execution_charge,
        }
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
        usage_recorded = await record_llm_usage_event(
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


def _get_async_job_agent_registry() -> Any:
    from framework.agents.registry_errors import AgentRegistryUnavailable

    tenant_key = get_current_tenant()
    if not tenant_key:
        raise AgentRegistryUnavailable(
            "Async job agent registry requires tenant context.",
            operation="get_async_job_agent_registry",
        )
    validate_tenant_name(tenant_key)

    try:
        from framework.agents.shared_registry import get_agent_registry

        return get_agent_registry()
    except RuntimeError as exc:
        raise AgentRegistryUnavailable(
            "Async job agent registry is not initialized.",
            tenant_key=tenant_key,
            operation="get_async_job_agent_registry",
        ) from exc


async def _load_async_job_parent_agent(agent_id: str) -> Any:
    from framework.agents.registry_errors import AgentRegistryUnavailable

    operation = "get_agent_by_id"
    fallback_reason = "registry_unavailable"
    registry_details: dict[str, str] = {"operation": operation}
    registry_exception: BaseException | None = None
    try:
        registry = _get_async_job_agent_registry()
        parent_agent = await registry.get_agent_by_id(agent_id)
    except AgentRegistryUnavailable as exc:
        registry_exception = exc
        operation = getattr(exc, "operation", None) or "get_agent_by_id"
        registry_details = exc.to_details()
        registry_details["error"] = str(exc)
    except SQLAlchemyError as exc:
        raise AgentRegistryUnavailable(
            "Async job registry lookup failed with database error.",
            tenant_key=get_current_tenant(),
            operation="get_agent_by_id",
            agent_id=agent_id,
        ) from exc
    else:
        if parent_agent is not None:
            return parent_agent
        fallback_reason = "registry_miss"
        registry_details["error"] = "registry returned no agent"

    logger.warning(
        "Async job registry lookup unavailable; falling back to direct agent factory build",
        extra={"agent_id": agent_id, **registry_details},
    )
    from framework.agents.agent_factory import AgentFactory

    try:
        fallback_agent = await AgentFactory.create_from_db(agent_id)
    except SQLAlchemyError as exc:
        raise AgentRegistryUnavailable(
            "Async job fallback agent build failed.",
            tenant_key=get_current_tenant(),
            operation="create_from_db",
            agent_id=agent_id,
        ) from exc
    if fallback_agent is None:
        message = f"Async job parent agent '{agent_id}' could not be loaded by registry or fallback factory."
        if registry_exception is not None:
            raise AgentRegistryUnavailable(
                message,
                tenant_key=get_current_tenant(),
                operation=operation,
                agent_id=agent_id,
            ) from registry_exception
        raise AgentRegistryUnavailable(
            message,
            tenant_key=get_current_tenant(),
            operation="create_from_db",
            agent_id=agent_id,
        )
    safe_increment(
        "batch.async_job.agent_registry_fallback",
        tags=[f"operation:{operation}", f"reason:{fallback_reason}"],
    )
    return fallback_agent


async def _deliver_batch_webhook(
    *,
    job_id: str,
    request: CompletionRequest,
    status: str,
    tenant_id: str | None,
) -> None:
    if not request.webhook_url:
        return
    try:
        webhook_url = await assert_url_fetch_allowed(request.webhook_url)
    except UnsafeUrlError as exc:
        logger.error(
            "Batch webhook URL rejected",
            extra={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        return

    job = await get_status(job_id)
    payload = {
        "id": job_id,
        "status": status,
        "progress": {
            "processed": job.get("processed_items") if job else None,
            "total": job.get("total_items") if job else None,
        },
        "error": job.get("error") if job else None,
        "metadata": {"operation": request.operation, "tenant_id": tenant_id},
    }
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "AgentFlow-Batch-Webhook"}
    if request.webhook_secret:
        digest = hmac.new(request.webhook_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers["X-AgentFlow-Signature"] = f"sha256={digest}"

    # Resolver/connector/session are hoisted outside the retry loop so we
    # don't allocate a fresh DNS resolver, TCP connector, and HTTP session
    # per attempt. aiohttp marks user-supplied resolvers as
    # `_resolver_owner = False` and won't close them when the connector
    # closes, so we own that lifecycle explicitly via `try/finally`.
    resolver = PublicNetworkResolver()
    try:
        connector = aiohttp.TCPConnector(resolver=resolver)
        timeout = aiohttp.ClientTimeout(total=WEBHOOK_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            for attempt in range(3):
                try:
                    async with session.post(
                        webhook_url,
                        data=body,
                        headers=headers,
                        allow_redirects=False,
                    ) as response:
                        if response.status in _WEBHOOK_REDIRECT_STATUSES:
                            # Redirects to follow-on hosts bypass our SSRF
                            # guard, so we surface them as a non-retryable
                            # configuration error — retrying just hits the
                            # same redirect 302 -> 302 -> 302.
                            logger.error(
                                "Batch webhook redirect rejected",
                                extra={"job_id": job_id, "status": response.status},
                            )
                            return
                        response.raise_for_status()
                        return
                except Exception as exc:  # noqa: BLE001 - webhook delivery is best-effort and retried
                    logger.warning(
                        "Batch webhook delivery failed",
                        extra={"job_id": job_id, "attempt": attempt + 1, "error": str(exc)},
                    )
                    if attempt < 2:
                        await asyncio.sleep(2**attempt)
    finally:
        await resolver.close()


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
            await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
        else:
            current = await get_status(job_id)
            logger.warning(
                "Batch job has no item checkpoints but mark_failed did not advance the job",
                extra={
                    "job_id": job_id,
                    "tenant_id": tenant_id,
                    "current_status": current.get("status") if current else None,
                },
            )
        logger.warning(error, extra={"job_id": job_id, "tenant_id": tenant_id})
        return False

    failed_items = int(status_counts.get("failed", 0))
    if failed_items == sum(status_counts.values()):
        error = f"All {failed_items} items failed"
        failed = await mark_failed(ownership, error)
        if failed:
            await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
        else:
            current = await get_status(job_id)
            logger.warning(
                "Batch job has only failed item checkpoints but mark_failed did not advance the job",
                extra={
                    "job_id": job_id,
                    "tenant_id": tenant_id,
                    "current_status": current.get("status") if current else None,
                },
            )
        logger.warning(error, extra={"job_id": job_id, "tenant_id": tenant_id})
        return False

    completed = await mark_completed(ownership)
    if not completed:
        current = await get_status(job_id)
        current_status = current.get("status") if current else None
        if current_status == "cancelled":
            logger.info(
                "Batch job has no pending items and remains cancelled by user request",
                extra={"job_id": job_id, "tenant_id": tenant_id},
            )
        else:
            logger.warning(
                "Batch job has no pending items but mark_completed did not advance the job",
                extra={"job_id": job_id, "tenant_id": tenant_id, "current_status": current_status},
            )
        return False
    await _deliver_batch_webhook(job_id=job_id, request=request, status="completed", tenant_id=tenant_id)
    logger.info(
        f"Batch job {job_id} completed from checkpoint with no pending items",
        extra={"job_id": job_id, "tenant_id": tenant_id},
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


def _format_checkpoint_results(
    *,
    job_id: str,
    item_chunk: list[tuple[int, Any]],
    results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    original_indexes = [original_index for original_index, _item in item_chunk]
    seen_local_indexes: set[int] = set()
    formatted: list[dict[str, Any]] = []
    for record in results:
        local_index = record.get("index")
        if not isinstance(local_index, int) or local_index < 0 or local_index >= len(original_indexes):
            raise RuntimeError(f"Batch job {job_id} returned invalid item index {local_index!r}")
        if local_index in seen_local_indexes:
            raise RuntimeError(f"Batch job {job_id} returned duplicate item index {local_index}")
        seen_local_indexes.add(local_index)
        formatted.append(
            {
                "index": original_indexes[local_index],
                "success": record["success"],
                "result": record["result"],
                "error": record["error"],
            }
        )
    if len(seen_local_indexes) != len(original_indexes):
        missing = sorted(set(range(len(original_indexes))) - seen_local_indexes)
        raise RuntimeError(f"Batch job {job_id} returned incomplete chunk results; missing indexes: {missing}")
    return formatted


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
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
        return
    batch_call_id = f"batch_{job_id}"
    try:
        model_policy_overlay = require_runtime_model_policy_overlay(request_payload, owner="batch completion job")
        budget_context = require_runtime_budget_context(request_payload, owner="batch completion job")
        runtime_scope_snapshot = require_runtime_scope_snapshot(request_payload, owner="batch completion job")
        resolved_tenant_id = require_non_empty_str(tenant_id, "tenant_id")
        resolved_user_id = require_non_empty_str(user_id, "user_id")
        cancellation_token = await register_call(batch_call_id, tenant=tenant_id, user_id=user_id)
    except Exception as exc:
        await mark_failed(ownership, str(exc))
        raise
    webhook_request: CompletionRequest | None = None
    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(
        ownership=ownership,
        role="batch",
        stop_event=heartbeat_stop,
    )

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
            batch_principal = build_internal_proxy_principal(
                tenant_id=resolved_tenant_id,
                user_id=resolved_user_id,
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
                    results = await asyncio.wait_for(
                        execute_operation(
                            config,
                            tenant_id=resolved_tenant_id,
                            max_concurrent=max_concurrent,
                            cancellation_token=cancellation_token,
                            usage_event_keys=[
                                f"batch_usage_{job_id}_{pending_item.index}" for pending_item in pending_items
                            ],
                        ),
                        timeout=BATCH_CHUNK_TIMEOUT_SECONDS,
                    )
            finally:
                current_auth_principal.reset(principal_token)
            chunk_formatted = _format_checkpoint_results(job_id=job_id, item_chunk=item_chunk, results=results)
            total_items += len(chunk_formatted)
            successful_items += sum(1 for record in chunk_formatted if record["success"])
            await save_results(ownership, chunk_formatted)
            refreshed = await refresh_processing_lease(ownership)
            if refreshed is None:
                logger.info(
                    "Stopping batch job because the processing lease is no longer active",
                    extra={"job_id": job_id, "tenant_id": tenant_id},
                )
                return

            ownership = refreshed

        completed = await mark_completed(ownership)
        if not completed:
            current = await get_status(job_id)
            current_status = current.get("status") if current else None
            if current_status == "cancelled":
                logger.info(
                    "Batch job completed work but remains cancelled by user request",
                    extra={"job_id": job_id, "tenant_id": tenant_id},
                )
            else:
                # `mark_completed` only returns False when the row has
                # already moved off `processing` (cancellation, manual
                # status change, or row deletion). Firing the
                # "completed" webhook in that state would lie to the
                # caller — log the anomaly and skip the webhook.
                logger.warning(
                    "Skipping completed webhook because mark_completed did not advance the job",
                    extra={
                        "job_id": job_id,
                        "tenant_id": tenant_id,
                        "current_status": current_status,
                    },
                )
            return
        await _deliver_batch_webhook(job_id=job_id, request=request, status="completed", tenant_id=tenant_id)

        logger.info(
            f"Batch job {job_id} completed successfully",
            extra={
                "job_id": job_id,
                "tenant_id": tenant_id,
                "total_items": total_items,
                "successful_items": successful_items,
            },
        )
    except OperationCancelled:
        await mark_cancelled(job_id, "Operation cancelled by user request")
        with contextlib.suppress(Exception):
            request = _completion_request_with_fallback_item(webhook_request, request_payload)
            await _deliver_batch_webhook(job_id=job_id, request=request, status="cancelled", tenant_id=tenant_id)
        logger.info(
            f"Batch job {job_id} cancelled",
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
    except BatchJobClaimLost:
        logger.info(
            "Stopping batch job because its processing claim was lost",
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
    except asyncio.TimeoutError:
        # `str(asyncio.TimeoutError())` is the empty string, so falling through
        # to the broad handler below would persist a blank `error` column —
        # operators couldn't tell a hung chunk from any other failure.
        timeout_message = f"Batch chunk timed out after {BATCH_CHUNK_TIMEOUT_SECONDS}s"
        logger.error(
            timeout_message,
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
        if await mark_failed(ownership, timeout_message):
            with contextlib.suppress(Exception):
                request = _completion_request_with_fallback_item(webhook_request, request_payload)
                await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
    except Exception as exc:
        logger.error(
            f"Batch job {job_id} failed: {exc}",
            exc_info=True,
            extra={
                "job_id": job_id,
                "tenant_id": tenant_id,
                "error": str(exc),
            },
        )
        if await mark_failed(ownership, str(exc)):
            with contextlib.suppress(Exception):
                request = _completion_request_with_fallback_item(webhook_request, request_payload)
                await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await deregister_call(batch_call_id)


async def _provider_batch_job_context(
    *, job_id: str, tenant_id: str
) -> tuple[BudgetContext, RuntimeScopeSnapshot | None]:
    """Restore the caller's funding and scope snapshots, never the worker's."""
    job = await get_status(job_id)
    if job is None:
        raise ProviderBatchError(f"Provider batch job {job_id} is missing")
    metadata = job["metadata"]
    if metadata["tenant_id"] != tenant_id:
        raise ProviderBatchError(f"Provider batch job {job_id} belongs to a different tenant")
    try:
        budget_context = BudgetContext.model_validate(metadata.get("budget_context"))
    except ValidationError as exc:
        raise ProviderBatchError(f"Provider batch job {job_id} has no valid trusted funding context") from exc
    try:
        runtime_scope_snapshot = require_runtime_scope_snapshot(metadata, owner="provider batch job")
    except ValueError as exc:
        raise ProviderBatchError(f"Provider batch job {job_id} has no valid runtime scope snapshot") from exc
    return budget_context, runtime_scope_snapshot


async def _provider_batch_usage_context(
    *, job_id: str, tenant_id: str
) -> tuple[BudgetContext, RuntimeScopeSnapshot | None, bool]:
    """Load funding for unavoidable spend accounting, allowing an unrecoverable legacy scope marker."""
    job = await get_status(job_id)
    if job is None:
        raise ProviderBatchError(f"Provider batch job {job_id} is missing")
    metadata = job.get("metadata")
    if not isinstance(metadata, dict) or metadata.get("tenant_id") != tenant_id:
        raise ProviderBatchError(f"Provider batch job {job_id} belongs to a different tenant")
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
    budget_context, runtime_scope_snapshot = await _provider_batch_job_context(
        job_id=ownership.job_id, tenant_id=tenant_id
    )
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


async def process_provider_batch_submission(
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str | None,
    user_id: str | None,
) -> None:
    """Admit, then submit, a queued completion job to a provider Batch API and release local ownership."""
    require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
    tenant_id = require_non_empty_str(tenant_id, "tenant_id")
    ownership = await mark_processing(job_id)
    if ownership is None:
        logger.info(
            "Skipping provider batch submission because job is not queued",
            extra={"job_id": job_id, "tenant_id": tenant_id},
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
        owner_user_id = require_non_empty_str(user_id, "user_id")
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
        principal_token = current_auth_principal.set(batch_principal)
        try:
            with (
                budget_context_scope(budget_context),
                runtime_model_policy_overlay_scope(
                    model_policy_overlay,
                    principal=batch_principal,
                ),
            ):
                request = await resolved_provider_batch_request(request, tenant_id)
        finally:
            current_auth_principal.reset(principal_token)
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
    except ProviderBatchNotAcceptedError as exc:
        logger.warning(
            "Provider authoritatively rejected batch submission",
            event="provider_batch.submission_rejected",
            data={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        if attempt is not None and charge_plan is not None and request is not None:
            await _record_unsent_provider_batch_attempt(
                attempt,
                tenant_id=tenant_id,
                charge_plan=charge_plan,
                model=request_model(request),
                provider_started=True,
                error_type=type(exc).__name__,
            )
        if await mark_failed(ownership, str(exc)):
            webhook_request = _completion_request_with_fallback_item(request, request_payload)
            await _deliver_batch_webhook(
                job_id=job_id,
                request=webhook_request,
                status="failed",
                tenant_id=tenant_id,
            )
    except Exception as exc:
        if submission_started:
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
                exc_info=True,
            )
            # The admitted hold stays: funder recovery parks the dispatched
            # attempt as unknown until a recovered batch settles it.
            return
        logger.error(
            f"Provider batch submission failed for job {job_id}: {exc}",
            event="provider_batch.submission_failed",
            data={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
            exc_info=True,
        )
        if attempt is not None and charge_plan is not None and request is not None:
            await _record_unsent_provider_batch_attempt(
                attempt,
                tenant_id=tenant_id,
                charge_plan=charge_plan,
                model=request_model(request),
                provider_started=False,
                error_type=type(exc).__name__,
            )
        if await mark_failed(ownership, str(exc)):
            with contextlib.suppress(Exception):
                webhook_request = _completion_request_with_fallback_item(request, request_payload)
                await _deliver_batch_webhook(
                    job_id=job_id, request=webhook_request, status="failed", tenant_id=tenant_id
                )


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
            extra={"job_id": ownership.job_id, "tenant_id": tenant_id},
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
            f"Submitted provider batch has an invalid durable request for job {job_id}: {exc}",
            exc_info=True,
            extra={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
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
                    await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
                return failed
            completed = await complete_provider_batch_poll(
                ownership,
                poll_result.provider_metadata,
                poll_result.item_results,
            )
            if completed:
                await _deliver_batch_webhook(job_id=job_id, request=request, status="completed", tenant_id=tenant_id)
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
                await _deliver_batch_webhook(job_id=job_id, request=request, status="cancelled", tenant_id=tenant_id)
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
                await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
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
            f"Provider batch polling evidence is incomplete for job {job_id}; releasing for retry: {exc}",
            exc_info=True,
            extra={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        return await release_provider_poll_lease(ownership)
    except Exception as exc:
        logger.error(
            f"Provider batch polling failed transiently for job {job_id}; releasing for retry: {exc}",
            exc_info=True,
            extra={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        return await release_provider_poll_lease(ownership)


def _provider_batch_item_count(provider_metadata: dict[str, Any]) -> int | None:
    raw_count = provider_metadata.get("item_count")
    return raw_count if type(raw_count) is int and raw_count >= 0 else None


def _validate_provider_item_results(
    job_id: str,
    item_results: list[dict[str, Any]],
    expected_count: int | None,
    *,
    require_complete: bool = True,
) -> None:
    seen_indexes: set[int] = set()
    for result in item_results:
        if not isinstance(result, dict):
            raise ProviderBatchError(f"Provider batch {job_id} returned a malformed item result")
        index = result.get("index")
        if not isinstance(index, int) or index < 0:
            raise ProviderBatchError(f"Provider batch {job_id} returned invalid item index {index!r}")
        if type(result.get("success")) is not bool:
            raise ProviderBatchError(f"Provider batch {job_id} returned invalid success state for item {index}")
        if expected_count is not None and index >= expected_count:
            raise ProviderBatchError(
                f"Provider batch {job_id} returned item index {index} outside expected range 0-{expected_count - 1}"
            )
        if index in seen_indexes:
            raise ProviderBatchError(f"Provider batch {job_id} returned duplicate item index {index}")
        seen_indexes.add(index)

    if not require_complete or expected_count is None or len(seen_indexes) == expected_count:
        return

    missing = sorted(set(range(expected_count)) - seen_indexes)
    sample = missing[:10]
    suffix = "" if len(missing) <= len(sample) else f" and {len(missing) - len(sample)} more"
    raise ProviderBatchError(
        f"Provider batch {job_id} returned incomplete item results; missing indexes: {sample}{suffix}"
    )


def _normalize_background_timeout_seconds(value: Any) -> float:
    if value is None:
        return BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timeout_seconds must be a positive number when provided")
    timeout_seconds = float(value)
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be greater than zero")
    return timeout_seconds


def _optional_bool_from_payload(value: Any, field_name: str) -> bool:
    if value is None:
        return False
    if type(value) is not bool:
        raise ValueError(f"{field_name} must be a boolean")
    return value


def _nullable_bool_from_payload(value: Any, field_name: str) -> bool | None:
    if value is not None and type(value) is not bool:
        raise ValueError(f"{field_name} must be a boolean when provided")
    return value


def _delegated_started_at_from_payload(value: Any) -> datetime | None:
    """Decode the delegating dispatcher's delegated-query instant.

    The dispatcher persisted the delegated-query row with this exact instant, so
    the background child must stamp its live turn from it rather than reading
    its own clock -- otherwise the child's first request and its scoped rebuild
    would render different ``<sent_at/>`` anchors and break its prompt-cache
    prefix on the very next turn.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("user_turn_started_at must be an ISO-8601 string when provided")
    return datetime.fromisoformat(value)


def _runtime_context_payload(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("request_context must be an object when provided")
    return value


def _require_async_job_internal_auth_marker(request_payload: dict[str, Any]) -> None:
    auth_mode = request_payload.get("background_auth_mode")
    if auth_mode != "internal_proxy":
        raise ValueError("Async jobs must declare background_auth_mode='internal_proxy'")


def _require_async_job_internal_auth(request_payload: dict[str, Any]) -> None:
    _require_async_job_internal_auth_marker(request_payload)
    if not get_internal_api_token():
        raise ValueError("INTERNAL_API_TOKEN is required to process async tool/sub-agent jobs")


def _normalize_async_job_raw_args(value: Any, *, operation: str) -> str:
    if operation == "tool_async" and value == "":
        return "{}"
    return require_non_empty_str(value, "raw_args")


def _require_async_tool_policy(*, request_payload: dict[str, Any], tool_obj: Any, tool_name: str) -> None:
    if request_payload.get("tool_supports_async") is not True:
        raise ValueError(f"Async tool job for '{tool_name}' must declare tool_supports_async=True")
    current_supports_async = tool_obj.supports_async
    current_auth = validate_tool_execution_policy(
        tool_name=tool_name,
        auth=tool_obj.auth,
        supports_async=current_supports_async,
    )
    if not current_supports_async:
        raise ValueError(f"Tool '{tool_name}' no longer supports async execution")
    expected_auth = request_payload.get("tool_auth")
    if expected_auth != current_auth:
        raise ValueError(
            f"Async tool job for '{tool_name}' auth policy drifted: queued={expected_auth!r}, current={current_auth!r}"
        )


async def process_async_job(
    job_id: str,
    *,
    request_payload: dict[str, Any],
    tenant_id: str | None,
    user_id: str | None,
) -> None:
    """Dispatch a persisted async tool/sub-agent job from worker state."""
    current_job = await get_status(job_id)
    current_status = str(current_job.get("status") or "") if current_job else ""
    if current_status != "queued":
        logger.info(
            "Skipping async job because it is no longer queued",
            extra={"job_id": job_id, "tenant_id": tenant_id, "status": current_status or "missing"},
        )
        return

    operation = require_non_empty_str(request_payload.get("operation"), "operation")
    if operation == BACKGROUND_FOLLOW_UP_OPERATION:
        from framework.services.background_follow_up_jobs import process_background_follow_up_job

        await process_background_follow_up_job(
            job_id=job_id,
            request_payload=request_payload,
            tenant_id=tenant_id,
        )
        return
    if operation in {
        CHILD_MESSAGE_WAKE_OPERATION,
        SUBTREE_CANCELLATION_OPERATION,
        "goal_check_now",
        "goal_continuation_follow_up",
        GOAL_PROGRESS_FOLLOW_UP_OPERATION,
        "goal_start_follow_up",
        "goal_turn_review",
        "goal_timer",
    }:
        _require_async_job_internal_auth_marker(request_payload)
    else:
        _require_async_job_internal_auth(request_payload)
    conversation_id = request_payload.get("conversation_id")
    agent_id = request_payload.get("agent_id")
    resolved_agent_id: str | None = None
    conversation: ConversationData | None = None
    if isinstance(agent_id, str) and agent_id:
        if agent_id != agent_id.strip():
            raise ValueError("agent_id cannot include leading or trailing whitespace")
        resolved_agent_id = agent_id
    elif isinstance(conversation_id, str) and conversation_id:
        if conversation_id != conversation_id.strip():
            raise ValueError("conversation_id cannot include leading or trailing whitespace")
        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation or not conversation.agent_id:
            raise ValueError(
                f"Conversation '{conversation_id}' is missing an agent_id required for async job dispatch."
            )
        resolved_agent_id = str(conversation.agent_id)
    else:
        raise ValueError("agent_id or conversation_id is required for async job dispatch")

    resolved_tenant_id = require_non_empty_str(tenant_id, "tenant_id")
    resolved_user_id = require_non_empty_str(user_id, "user_id")
    budget_context = (
        None
        if operation == SUBTREE_CANCELLATION_OPERATION
        else require_runtime_budget_context(request_payload, owner=f"{operation} job")
    )
    runtime_scope_snapshot = (
        None
        if operation == SUBTREE_CANCELLATION_OPERATION
        else require_runtime_scope_snapshot(request_payload, owner=f"{operation} job")
    )
    set_full_context(
        bearer_token=None,
        agent_id=resolved_agent_id,
        auth_principal=build_internal_proxy_principal(
            tenant_id=resolved_tenant_id,
            user_id=resolved_user_id,
            runtime_budget_context=budget_context,
            runtime_scope_snapshot=runtime_scope_snapshot,
        ),
    )
    partition_binding = contextlib.ExitStack()
    try:
        # Queued work runs as an internal principal with no request scope. Keep it in the
        # durable partition of the conversation that queued it, as the originating chat was.
        if conversation is None and isinstance(conversation_id, str) and conversation_id:
            conversation = await ConversationService.get_conversation(conversation_id)
        if conversation is not None:
            partition_binding.enter_context(
                bound_scope_partition(conversation.scope_partition_key, creation_scope=conversation.creation_scope)
            )
        if operation == "goal_check_now":
            overlay = require_runtime_model_policy_overlay(request_payload, owner="goal check-now job")
            expected_goal_version = request_payload.get("goal_version")
            if isinstance(expected_goal_version, bool) or not isinstance(expected_goal_version, int):
                raise ValueError("goal_version must be a positive integer")
            if expected_goal_version <= 0:
                raise ValueError("goal_version must be a positive integer")
            with runtime_model_policy_overlay_scope(overlay):
                await process_goal_check_now_job(
                    job_id=job_id,
                    goal_id=require_non_empty_str(request_payload.get("goal_id"), "goal_id"),
                    expected_goal_version=expected_goal_version,
                )
            return
        if operation == CHILD_MESSAGE_WAKE_OPERATION:
            overlay = require_runtime_model_policy_overlay(request_payload, owner="child-message wake job")
            with runtime_model_policy_overlay_scope(overlay):
                await process_child_message_wake_job(
                    job_id=job_id,
                    request_payload=request_payload,
                    tenant_id=resolved_tenant_id,
                    user_id=resolved_user_id,
                )
            return
        if operation == SUBTREE_CANCELLATION_OPERATION:
            await process_subtree_cancellation_job(
                job_id=job_id,
                request_payload=request_payload,
                tenant_id=resolved_tenant_id,
                user_id=resolved_user_id,
            )
            return
        if operation == "goal_continuation_follow_up":
            overlay = require_runtime_model_policy_overlay(request_payload, owner="goal continuation job")
            with runtime_model_policy_overlay_scope(overlay):
                await process_goal_continuation_follow_up_job(
                    job_id=job_id,
                    continuation_id=require_non_empty_str(request_payload.get("continuation_id"), "continuation_id"),
                    idempotency_key=require_non_empty_str(request_payload.get("idempotency_key"), "idempotency_key"),
                    user_id=resolved_user_id,
                )
            return
        if operation == GOAL_PROGRESS_FOLLOW_UP_OPERATION:
            overlay = require_runtime_model_policy_overlay(request_payload, owner="goal progress job")
            goal_version = request_payload.get("goal_version")
            if isinstance(goal_version, bool) or not isinstance(goal_version, int) or goal_version <= 0:
                raise ValueError("goal_version must be a positive integer")
            eval_environment = request_payload.get("eval_environment")
            if eval_environment is not None:
                eval_environment = require_non_empty_str(eval_environment, "eval_environment")
            wake_reason = request_payload.get("wake_reason")
            wake_payload = request_payload.get("wake_payload")
            if (wake_reason is None) != (wake_payload is None):
                raise ValueError("wake_reason and wake_payload must be provided together")
            if wake_reason is not None:
                wake_reason = require_non_empty_str(wake_reason, "wake_reason")
                if not isinstance(wake_payload, dict):
                    raise ValueError("wake_payload must be a JSON object")
                from framework.services.goal_wake import PROGRESS_WAKE_REASONS, WakeReason

                parsed_wake_reason = WakeReason(wake_reason)
                if parsed_wake_reason not in PROGRESS_WAKE_REASONS:
                    raise ValueError(f"Goal progress job cannot dispatch {parsed_wake_reason.value}")
                wake_reason = parsed_wake_reason.value
            with runtime_model_policy_overlay_scope(overlay):
                await process_goal_progress_follow_up_job(
                    job_id=job_id,
                    goal_id=require_non_empty_str(request_payload.get("goal_id"), "goal_id"),
                    goal_version=goal_version,
                    reason_key=require_non_empty_str(request_payload.get("reason_key"), "reason_key"),
                    user_id=resolved_user_id,
                    eval_environment=eval_environment,
                    wake_reason=wake_reason,
                    wake_payload=wake_payload,
                )
            return
        if operation == "goal_start_follow_up":
            overlay = require_runtime_model_policy_overlay(request_payload, owner="goal start job")
            with runtime_model_policy_overlay_scope(overlay):
                await process_goal_start_follow_up_job(
                    job_id=job_id,
                    goal_id=require_non_empty_str(request_payload.get("goal_id"), "goal_id"),
                    conversation_run_id=require_non_empty_str(
                        request_payload.get("conversation_run_id"),
                        "conversation_run_id",
                    ),
                    root_call_id=require_non_empty_str(request_payload.get("root_call_id"), "root_call_id"),
                    user_id=resolved_user_id,
                )
            return
        if operation == "goal_timer":
            overlay = require_runtime_model_policy_overlay(request_payload, owner="goal timer job")
            wake_payload = request_payload.get("wake_payload")
            if not isinstance(wake_payload, dict):
                raise ValueError("wake_payload must be a JSON object")
            with runtime_model_policy_overlay_scope(overlay):
                await process_goal_timer_job(
                    job_id=job_id,
                    goal_id=require_non_empty_str(request_payload.get("goal_id"), "goal_id"),
                    continuation_id=require_non_empty_str(request_payload.get("continuation_id"), "continuation_id"),
                    branch_id=require_non_empty_str(request_payload.get("branch_id"), "branch_id"),
                    wake_reason=require_non_empty_str(request_payload.get("wake_reason"), "wake_reason"),
                    wake_payload=wake_payload,
                )
            return
        if operation == "goal_turn_review":
            overlay = require_runtime_model_policy_overlay(request_payload, owner="goal turn review job")
            expected_goal_version = request_payload.get("expected_goal_version")
            if isinstance(expected_goal_version, bool) or not isinstance(expected_goal_version, int):
                raise ValueError("expected_goal_version must be a positive integer")
            if expected_goal_version <= 0:
                raise ValueError("expected_goal_version must be a positive integer")
            with runtime_model_policy_overlay_scope(overlay):
                await process_goal_turn_review_job(
                    job_id=job_id,
                    conversation_id=require_non_empty_str(request_payload.get("conversation_id"), "conversation_id"),
                    root_call_id=require_non_empty_str(request_payload.get("root_call_id"), "root_call_id"),
                    goal_id=require_non_empty_str(request_payload.get("goal_id"), "goal_id"),
                    expected_goal_version=expected_goal_version,
                    agent_id=resolved_agent_id,
                )
            return

        parent_agent = await _load_async_job_parent_agent(resolved_agent_id)
        set_agent_name(parent_agent.name)
        tool_assignment_agent_id = getattr(parent_agent, "_tool_assignment_agent_id", None) or getattr(
            parent_agent, "_db_agent_id", None
        )
        expected_tool_fingerprints = getattr(parent_agent, "_active_tool_policy_fingerprints", None)
        parent_agent_id = getattr(parent_agent, "_db_agent_id", None)
        expected_relationship_fingerprints = getattr(parent_agent, "_active_sub_agent_fingerprints", None)
        tool_call_id = require_non_empty_str(request_payload.get("tool_call_id"), "tool_call_id")
        tool_name = require_non_empty_str(request_payload.get("tool_name"), "tool_name")
        raw_args = _normalize_async_job_raw_args(request_payload.get("raw_args"), operation=operation)
        parent_call_id = require_non_empty_str(request_payload.get("parent_call_id"), "parent_call_id")
        root_call_id_raw = request_payload.get("root_call_id")
        root_call_id = require_non_empty_str(root_call_id_raw, "root_call_id") if root_call_id_raw is not None else None
        timeout_seconds = _normalize_background_timeout_seconds(request_payload.get("timeout_seconds"))
        if operation == "sub_agent_async":
            overlay = require_runtime_model_policy_overlay(request_payload, owner="sub-agent job")
            request_context = RuntimeContext.from_payload(
                _runtime_context_payload(request_payload.get("request_context"))
            )
            approval_config_payload = request_payload.get("approval_config")
            approval_config = (
                ApprovalConfig.model_validate(approval_config_payload) if approval_config_payload is not None else None
            )
            entry = parent_agent.tool_manager.get_tool(tool_name)
            if entry is None or entry.role != ExecutionType.SUB_AGENT:
                raise ValueError(f"Sub-agent '{tool_name}' not found on parent agent '{parent_agent.name}'")
            sub_agent = entry
            if "continued_from_task_id" in request_payload:
                approval_config = apply_tool_approval_policy(
                    tool_name,
                    parent_agent.tool_manager.get_effective_approval_config(tool_name),
                    policy=request_payload["continuation_approval_policy"],
                    declared_approval_config=sub_agent.approval_config,
                )
            scoped_history = request_payload.get("scoped_history")
            if scoped_history is None:
                scoped_history = []
            if not isinstance(scoped_history, list):
                raise ValueError("scoped_history must be a list when provided")
            sub_agent_guard_kwargs: dict[str, Any] = {}
            if parent_agent_id is not None:
                sub_agent_guard_kwargs = {
                    "parent_agent_id": parent_agent_id,
                    "expected_relationship_fingerprints": expected_relationship_fingerprints,
                }
            depth = request_payload.get("depth")
            if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
                raise ValueError(
                    "sub_agent_async job requires an integer 'depth' >= 1 — a delegated "
                    "sub-agent never runs at the conversation-root position (depth 0)"
                )
            with runtime_model_policy_overlay_scope(overlay):
                await process_sub_agent_job(
                    job_id=job_id,
                    sub_agent=sub_agent,
                    raw_args=raw_args,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    conversation_id=conversation_id,
                    message_id=request_payload.get("message_id"),
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    scoped_history=scoped_history,
                    depth=depth,
                    initial_seq=request_payload.get("initial_seq"),
                    seq_block_end=request_payload.get("seq_block_end"),
                    model=request_payload.get("model"),
                    temperature=request_payload.get("temperature"),
                    max_tokens=request_payload.get("max_tokens"),
                    top_p=request_payload.get("top_p"),
                    frequency_penalty=request_payload.get("frequency_penalty"),
                    presence_penalty=request_payload.get("presence_penalty"),
                    reasoning=request_payload.get("reasoning"),
                    include_reasoning=(
                        _optional_bool_from_payload(request_payload["include_reasoning"], "include_reasoning")
                        if request_payload.get("include_reasoning") is not None
                        else None
                    ),
                    show_reasoning=_nullable_bool_from_payload(request_payload.get("show_reasoning"), "show_reasoning"),
                    voice=request_payload.get("voice"),
                    style=request_payload.get("style"),
                    verbosity=request_payload.get("verbosity"),
                    skip_initial_pending_injection_check=_optional_bool_from_payload(
                        request_payload.get("skip_initial_pending_injection_check"),
                        "skip_initial_pending_injection_check",
                    ),
                    user_turn_started_at=_delegated_started_at_from_payload(
                        request_payload.get("user_turn_started_at")
                    ),
                    mcp_use_user_credential=_optional_bool_from_payload(
                        request_payload.get("mcp_use_user_credential"),
                        "mcp_use_user_credential",
                    ),
                    persist_trace_phases=_optional_bool_from_payload(
                        request_payload.get("persist_trace_phases"),
                        "persist_trace_phases",
                    ),
                    request_context=request_context,
                    approval_config=approval_config,
                    timeout_seconds=timeout_seconds,
                    completion_mode=request_payload.get("completion_mode", "automatic"),
                    **sub_agent_guard_kwargs,
                )
            return

        if operation == "tool_async":
            overlay = require_runtime_model_policy_overlay(request_payload, owner="tool job")
            runtime_snapshot = ToolRuntimeSnapshot.from_payload(request_payload.get("tool_runtime"))
            tool_obj = parent_agent.tool_manager.get_tool(tool_name)
            if tool_obj is None:
                raise ValueError(f"Tool '{tool_name}' not found on parent agent '{parent_agent.name}'")
            _require_async_tool_policy(request_payload=request_payload, tool_obj=tool_obj, tool_name=tool_name)
            has_approval_override = parent_agent.tool_manager.has_approval_override(tool_name)
            tool_guard_kwargs: dict[str, Any] = {}
            if tool_assignment_agent_id is not None:
                tool_guard_kwargs = {
                    "tool_assignment_agent_id": tool_assignment_agent_id,
                    "expected_tool_fingerprints": expected_tool_fingerprints,
                }
            with runtime_model_policy_overlay_scope(overlay):
                await process_tool_job(
                    job_id=job_id,
                    tool_obj=tool_obj,
                    raw_args=raw_args,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    conversation_id=conversation_id,
                    message_id=request_payload.get("message_id"),
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    persist_trace_phases=_optional_bool_from_payload(
                        request_payload.get("persist_trace_phases"),
                        "persist_trace_phases",
                    ),
                    runtime_snapshot=runtime_snapshot,
                    approval_config_override=(
                        parent_agent.tool_manager.get_approval_override(tool_name) if has_approval_override else None
                    ),
                    has_approval_config_override=has_approval_override,
                    locked_arguments=parent_agent.tool_manager.get_locked_arguments(tool_name),
                    filled_arguments=request_payload.get("filled_arguments"),
                    timeout_seconds=timeout_seconds,
                    **tool_guard_kwargs,
                )
            return

        raise ValueError(f"Unsupported async operation '{operation}'")
    finally:
        partition_binding.close()
        clear_context()


async def process_goal_check_now_job(
    *,
    job_id: str,
    goal_id: str,
    expected_goal_version: int,
) -> None:
    """Run a persisted user-requested goal reassessment."""
    try:
        ownership = await mark_processing(job_id)
    except (TypeError, ValueError, RuntimeError):
        logger.warning(
            f"mark_processing raised for goal check-now job {job_id}; cleaning up",
            event="goal_check_now_mark_processing_failed",
            data={"job_id": job_id},
            exc_info=True,
        )
        return
    if ownership is None:
        logger.info(
            "Skipping goal check-now job because job is not queued",
            event="goal_check_now_job_skipped",
            data={"job_id": job_id},
        )
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(
        ownership=ownership,
        role="goal-check-now",
        stop_event=heartbeat_stop,
    )
    try:
        from framework.services.goal_background_run_guard import ensure_goal_background_run_slot
        from framework.services.goal_check_now_jobs import GOAL_CHECK_NOW_REASON_KEY, USER_CHECK_NOW_SEED_NOTE
        from framework.services.goal_progress_follow_up import (
            goal_progress_follow_up_call_id,
            run_goal_progress_follow_up,
        )
        from framework.services.goal_service import GoalService

        snapshot = await GoalService.get_goal(goal_id)
        if snapshot is None:
            raise ValueError(f"Goal {goal_id} not found for check-now reassessment")

        if snapshot.goal.version == expected_goal_version:
            await ensure_goal_background_run_slot(
                conversation_id=snapshot.goal.conversation_id,
                root_call_id=goal_progress_follow_up_call_id(
                    goal_id,
                    expected_goal_version,
                    reason_key=GOAL_CHECK_NOW_REASON_KEY,
                ),
            )
            await run_goal_progress_follow_up(
                snapshot,
                reason_key=GOAL_CHECK_NOW_REASON_KEY,
                seed_note=USER_CHECK_NOW_SEED_NOTE,
                allow_waiting_start=True,
                expected_start_version=expected_goal_version,
            )
        await mark_completed(ownership)
    except GoalBackgroundRunInFlightError as exc:
        if await defer_processing_job(
            ownership,
            str(exc),
            delay_seconds=_GOAL_CHECK_NOW_DEFER_SECONDS,
        ):
            logger.info(
                "Goal check-now job deferred because another run is in flight",
                event="goal_check_now_job_deferred",
                data={
                    "job_id": job_id,
                    "goal_id": goal_id,
                    "active_run_id": exc.active_run_id,
                    "active_root_call_id": exc.active_root_call_id,
                },
            )
            return
        await mark_failed(ownership, str(exc))
    except BatchJobClaimLost:
        return
    except Exception as exc:  # noqa: BLE001 - worker must persist terminal state for retry/visibility.
        logger.error(
            "Goal check-now job failed",
            event="goal_check_now_job_failed",
            data={"job_id": job_id, "goal_id": goal_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        await mark_failed(ownership, str(exc))
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


async def process_goal_continuation_follow_up_job(
    *,
    job_id: str,
    continuation_id: str,
    idempotency_key: str,
    user_id: str,
) -> None:
    """Run a persisted goal continuation follow-up from the async worker."""
    try:
        ownership = await mark_processing(job_id)
    except (TypeError, ValueError, RuntimeError):
        logger.warning(f"mark_processing raised for goal continuation job {job_id}; cleaning up", exc_info=True)
        return
    if ownership is None:
        logger.info(
            "Skipping goal continuation follow-up job because job is not queued",
            extra={"job_id": job_id, "continuation_id": continuation_id},
        )
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(
        ownership=ownership, role="goal-continuation", stop_event=heartbeat_stop
    )
    try:
        from framework.services.goal_continuation_runner import run_goal_wake_follow_up
        from framework.services.goal_service import GoalService

        record = await GoalService.get_continuation_request_record(
            continuation_id,
            idempotency_key=idempotency_key,
        )
        _validate_goal_continuation_job_owner(record, user_id)
        logger.info(
            "Goal continuation follow-up job started",
            event="goal_continuation_follow_up_job_started",
            data={
                "job_id": job_id,
                "continuation_id": continuation_id,
                "idempotency_key": idempotency_key,
                "goal_id": record.snapshot.goal.id,
                "conversation_id": record.snapshot.goal.conversation_id,
            },
        )
        handled_snapshot = await run_goal_wake_follow_up(record)
        result = {
            "status": "completed",
            "continuation_id": continuation_id,
            "goal_id": record.snapshot.goal.id,
            "goal_status": (
                handled_snapshot.goal.status if handled_snapshot is not None else record.snapshot.goal.status
            ),
        }
        await save_results(ownership, _single_result(True, result))
        await mark_completed(ownership)
        logger.info(
            "Goal continuation follow-up job completed",
            event="goal_continuation_follow_up_job_completed",
            data={
                "job_id": job_id,
                "continuation_id": continuation_id,
                "idempotency_key": idempotency_key,
                "goal_id": record.snapshot.goal.id,
                "conversation_id": record.snapshot.goal.conversation_id,
                "goal_status": result["goal_status"],
            },
        )
    except GoalBackgroundRunInFlightError as exc:
        retry_outcome = await _retry_goal_background_run_conflict(ownership, exc)
        if retry_outcome is RetryProcessingOutcome.REQUEUED:
            logger.info(
                "Goal continuation follow-up deferred because another run is in flight",
                event="goal_continuation_follow_up_deferred",
                data={
                    "job_id": job_id,
                    "continuation_id": continuation_id,
                    "idempotency_key": idempotency_key,
                    "active_run_id": exc.active_run_id,
                    "active_root_call_id": exc.active_root_call_id,
                },
            )
            return
        if retry_outcome is RetryProcessingOutcome.CLAIM_LOST:
            return
        from framework.services.goal_continuation_runner import record_goal_continuation_busy_failure

        busy_snapshot = await record_goal_continuation_busy_failure(record)
        if busy_snapshot is None:
            raise RuntimeError("Goal continuation busy checkpoint was not recorded") from exc
        with contextlib.suppress(Exception):
            await save_results(
                ownership,
                _single_result(
                    False,
                    {
                        "error_message": str(exc),
                        "error_type": type(exc).__name__,
                        "continuation_id": continuation_id,
                    },
                ),
            )
        await mark_failed(ownership, str(exc))
    except BatchJobClaimLost:
        return
    except Exception as exc:  # noqa: BLE001 - worker must persist terminal state for durable callback processing.
        logger.error(
            "Goal continuation follow-up job failed",
            event="goal_continuation_follow_up_job_failed",
            data={
                "job_id": job_id,
                "continuation_id": continuation_id,
                "idempotency_key": idempotency_key,
                "error_type": type(exc).__name__,
            },
            exc_info=True,
        )
        error = {
            "error_message": str(exc),
            "error_type": type(exc).__name__,
            "continuation_id": continuation_id,
        }
        with contextlib.suppress(Exception):
            await save_results(ownership, _single_result(False, error))
        await mark_failed(ownership, str(exc))
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


async def process_goal_progress_follow_up_job(
    *,
    job_id: str,
    goal_id: str,
    goal_version: int,
    reason_key: str,
    user_id: str,
    eval_environment: str | None = None,
    wake_reason: str | None = None,
    wake_payload: dict[str, Any] | None = None,
) -> None:
    """Run a persisted goal progress reassessment from the async worker."""
    try:
        ownership = await mark_processing(job_id)
    except (TypeError, ValueError, RuntimeError):
        logger.warning(
            "Mark processing raised for goal progress job",
            event="goal_progress_follow_up_mark_processing_failed",
            data={"job_id": job_id},
            exc_info=True,
        )
        return
    if ownership is None:
        logger.info(
            "Skipping goal progress follow-up job because job is not queued",
            event="goal_progress_follow_up_job_skipped",
            data={"job_id": job_id, "reason": "job_not_queued"},
        )
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(
        ownership=ownership, role="goal-progress", stop_event=heartbeat_stop
    )
    try:
        from framework.services.goal_progress_follow_up import run_goal_progress_follow_up
        from framework.services.goal_service import GoalService

        snapshot = await GoalService.get_goal(goal_id)
        if snapshot is None:
            raise ValueError(f"Goal {goal_id} not found for progress follow-up")
        if not await verify_conversation_access(
            snapshot.goal.conversation_id,
            user_id,
            required_access_level="editor",
        ):
            raise PermissionError("Goal progress follow-up run user no longer has conversation edit access")

        with optional_eval_environment_scope(eval_environment):
            handled_snapshot = await run_goal_progress_follow_up(
                snapshot,
                reason_key=reason_key,
                allow_waiting_start=wake_reason is not None,
                run_user_id=user_id,
                wake_reason=wake_reason,
                wake_payload=wake_payload,
            )
        if handled_snapshot is None:
            raise RuntimeError("Goal progress follow-up did not persist a resulting goal snapshot")
        result = {
            "status": "completed",
            "goal_id": goal_id,
            "goal_status": handled_snapshot.goal.status,
            "enqueued_goal_version": goal_version,
            "completed_goal_version": handled_snapshot.goal.version,
        }
        await save_results(ownership, _single_result(True, result))
        await mark_completed(ownership)
    except GoalBackgroundRunInFlightError as exc:
        retry_outcome = await _retry_goal_background_run_conflict(ownership, exc)
        if retry_outcome is RetryProcessingOutcome.REQUEUED:
            return
        if retry_outcome is RetryProcessingOutcome.CLAIM_LOST:
            return
        from framework.services.goal_progress_follow_up import record_goal_progress_busy_failure

        busy_snapshot = await record_goal_progress_busy_failure(
            snapshot,
            idempotency_key=f"goal_progress_busy:{job_id}",
        )
        if busy_snapshot is None:
            raise RuntimeError("Goal progress busy checkpoint was not recorded") from exc
        with contextlib.suppress(Exception):
            await save_results(
                ownership,
                _single_result(
                    False,
                    {"error_message": str(exc), "error_type": type(exc).__name__, "goal_id": goal_id},
                ),
            )
        await mark_failed(ownership, str(exc))
    except BatchJobClaimLost:
        return
    except Exception as exc:  # noqa: BLE001 - worker must persist terminal state for retry/visibility.
        logger.error(
            "Goal progress follow-up job failed",
            event="goal_progress_follow_up_job_failed",
            data={"job_id": job_id, "goal_id": goal_id, "reason_key": reason_key, "error_type": type(exc).__name__},
            exc_info=True,
        )
        with contextlib.suppress(Exception):
            await save_results(
                ownership,
                _single_result(
                    False,
                    {"error_message": str(exc), "error_type": type(exc).__name__, "goal_id": goal_id},
                ),
            )
        await mark_failed(ownership, str(exc))
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


async def process_goal_start_follow_up_job(
    *,
    job_id: str,
    goal_id: str,
    conversation_run_id: str,
    root_call_id: str,
    user_id: str,
) -> None:
    """Run a persisted goal-start follow-up from the async worker."""
    try:
        ownership = await mark_processing(job_id)
    except (TypeError, ValueError, RuntimeError):
        logger.warning(f"mark_processing raised for goal start job {job_id}; cleaning up", exc_info=True)
        return
    if ownership is None:
        logger.info("Skipping goal start follow-up job because job is not queued", extra={"job_id": job_id})
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(
        ownership=ownership, role="goal-start", stop_event=heartbeat_stop
    )
    try:
        from framework.services.goal_service import GoalService
        from framework.services.goal_start_follow_up import run_goal_start_follow_up

        snapshot = await GoalService.get_goal(goal_id)
        if snapshot is None:
            raise ValueError(f"Goal {goal_id} not found for start follow-up")
        if snapshot.goal.created_by_user_id is not None and snapshot.goal.created_by_user_id != user_id:
            raise ValueError("Goal start follow-up job user does not match the goal owner")

        handled_snapshot = await run_goal_start_follow_up(
            snapshot,
            conversation_run_id=conversation_run_id,
            root_call_id=root_call_id,
        )
        result = {
            "status": "completed",
            "goal_id": goal_id,
            "goal_status": handled_snapshot.goal.status if handled_snapshot is not None else snapshot.goal.status,
        }
        await save_results(ownership, _single_result(True, result))
        await mark_completed(ownership)
    except GoalBackgroundRunInFlightError as exc:
        retry_outcome = await _retry_goal_background_run_conflict(ownership, exc)
        if retry_outcome is RetryProcessingOutcome.REQUEUED:
            return
        if retry_outcome is RetryProcessingOutcome.CLAIM_LOST:
            return
        from framework.services.goal_start_follow_up import record_goal_start_busy_failure

        busy_snapshot = await record_goal_start_busy_failure(snapshot)
        if busy_snapshot is None:
            raise RuntimeError("Goal start busy checkpoint was not recorded") from exc
        from framework.services.agent_chat_runtime import settle_conversation_run

        await settle_conversation_run(
            run_id=conversation_run_id,
            status="failed",
            error_info={"error_type": type(exc).__name__, "error_message": str(exc)},
        )
        with contextlib.suppress(Exception):
            await save_results(
                ownership,
                _single_result(
                    False,
                    {"error_message": str(exc), "error_type": type(exc).__name__, "goal_id": goal_id},
                ),
            )
        await mark_failed(ownership, str(exc))
    except BatchJobClaimLost:
        return
    except Exception as exc:  # noqa: BLE001 - worker must persist terminal state for retry/visibility.
        logger.error(
            "Goal start follow-up job failed",
            event="goal_start_follow_up_job_failed",
            data={"job_id": job_id, "goal_id": goal_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        with contextlib.suppress(Exception):
            await save_results(
                ownership,
                _single_result(
                    False,
                    {"error_message": str(exc), "error_type": type(exc).__name__, "goal_id": goal_id},
                ),
            )
        await mark_failed(ownership, str(exc))
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


async def process_goal_timer_job(
    *,
    job_id: str,
    goal_id: str,
    continuation_id: str,
    branch_id: str,
    wake_reason: str,
    wake_payload: dict[str, Any],
) -> WakeResult | None:
    """Convert a due goal timer into a durable wake."""
    ownership = await mark_processing(job_id)
    if ownership is None:
        return None
    try:
        from framework.services.goal_wake import WakeReason, wake_goal

        reason = WakeReason(wake_reason)
        if reason not in {WakeReason.TIMER_FIRED, WakeReason.SYSTEM_RECHECK}:
            raise ValueError(f"Goal timer cannot dispatch {reason.value}")
        result = await wake_goal(
            goal_id,
            reason=reason,
            payload=wake_payload,
            continuation_id=continuation_id,
            branch_id=branch_id if reason is WakeReason.TIMER_FIRED else None,
        )
        await save_results(
            ownership,
            _single_result(True, {"status": "completed", "continuation_id": continuation_id}),
        )
        await mark_completed(ownership)
        return result
    except BatchJobClaimLost:
        return None
    except Exception as exc:  # noqa: BLE001 - delayed wake jobs must persist retry or terminal failure.
        from config.settings import GOAL_BACKGROUND_JOB_MAX_ATTEMPTS

        retry_outcome = await retry_processing_job(
            ownership,
            str(exc),
            max_attempts=GOAL_BACKGROUND_JOB_MAX_ATTEMPTS,
            retry_backoff_seconds=30,
        )
        if retry_outcome is RetryProcessingOutcome.REQUEUED:
            logger.warning(
                "Goal timer job failed and was requeued",
                event="goal_timer_job_requeued",
                data={
                    "job_id": job_id,
                    "continuation_id": continuation_id,
                    "error_type": type(exc).__name__,
                },
                exc_info=True,
            )
            return None
        if retry_outcome is RetryProcessingOutcome.CLAIM_LOST:
            return None
        with contextlib.suppress(Exception):
            await save_results(
                ownership,
                _single_result(
                    False,
                    {
                        "error_message": str(exc),
                        "error_type": type(exc).__name__,
                        "continuation_id": continuation_id,
                    },
                ),
            )
        logger.error(
            "Goal timer job failed",
            event="goal_timer_job_failed",
            data={
                "job_id": job_id,
                "continuation_id": continuation_id,
                "error_type": type(exc).__name__,
            },
            exc_info=True,
        )
        await mark_failed(ownership, str(exc))
        return None


async def process_goal_turn_review_job(
    *,
    job_id: str,
    conversation_id: str,
    root_call_id: str,
    goal_id: str,
    expected_goal_version: int,
    agent_id: str,
) -> None:
    """Run a persisted advisory review of a completed goal turn."""
    try:
        ownership = await mark_processing(job_id)
    except (TypeError, ValueError, RuntimeError):
        logger.warning(
            "mark_processing raised for goal turn review job",
            event="goal_turn_review_mark_processing_failed",
            data={"job_id": job_id},
            exc_info=True,
        )
        return
    if ownership is None:
        logger.info(
            "Skipping goal turn review job because job is not queued",
            event="goal_turn_review_job_skipped",
            data={"job_id": job_id},
        )
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(
        ownership=ownership, role="goal-turn-review", stop_event=heartbeat_stop
    )
    try:
        from framework.services.goal_turn_review import review_goal_turn

        await review_goal_turn(
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            goal_id=goal_id,
            expected_goal_version=expected_goal_version,
            agent_id=agent_id,
        )
        await mark_completed(ownership)
    except BatchJobClaimLost:
        return
    except Exception as exc:  # noqa: BLE001 - worker must persist terminal state for retry/visibility.
        from config.settings import GOAL_BACKGROUND_JOB_MAX_ATTEMPTS

        retry_outcome = await retry_processing_job(
            ownership,
            str(exc),
            max_attempts=GOAL_BACKGROUND_JOB_MAX_ATTEMPTS,
            retry_backoff_seconds=30,
        )
        if retry_outcome is RetryProcessingOutcome.REQUEUED:
            logger.warning(
                "Goal turn review job failed and was requeued",
                event="goal_turn_review_job_requeued",
                data={"job_id": job_id, "goal_id": goal_id, "error_type": type(exc).__name__},
                exc_info=True,
            )
            return
        if retry_outcome is RetryProcessingOutcome.CLAIM_LOST:
            return
        logger.error(
            "Goal turn review job failed",
            event="goal_turn_review_job_failed",
            data={"job_id": job_id, "goal_id": goal_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        await mark_failed(ownership, str(exc))
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


def _validate_goal_continuation_job_owner(record: Any, user_id: str) -> None:
    goal_owner_user_id = record.snapshot.goal.created_by_user_id
    if goal_owner_user_id is not None and goal_owner_user_id != user_id:
        raise ValueError("Goal continuation follow-up job user does not match the goal owner")


async def _retry_goal_background_run_conflict(
    ownership: BatchJobOwnership,
    error: GoalBackgroundRunInFlightError,
) -> RetryProcessingOutcome:
    from config.settings import GOAL_BACKGROUND_RUN_CONFLICT_MAX_ATTEMPTS

    return await retry_processing_job(
        ownership,
        str(error),
        max_attempts=GOAL_BACKGROUND_RUN_CONFLICT_MAX_ATTEMPTS,
        retry_backoff_seconds=30,
    )


async def process_artifact_goal_follow_up_job(
    job_id: str,
    *,
    request_payload: dict[str, Any],
    tenant_id: str | None,
    user_id: str | None,
) -> None:
    """Run a persisted hidden root follow-up (artifact action, goal progress, or question answer)."""
    from framework.artifacts.follow_up import (
        ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
        ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY,
        GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
        KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY,
        trigger_artifact_action_follow_up,
        trigger_goal_progress_after_artifact_action,
    )
    from framework.knowledge.scope_policy import KnowledgeBaseScopeProjection
    from framework.services.question_answer_follow_up import (
        QUESTION_ANSWER_FOLLOW_UP_OPERATION,
        fail_question_answer_follow_up_run,
        trigger_question_answer_follow_up,
    )

    model_policy_overlay = require_runtime_model_policy_overlay(
        request_payload,
        owner="artifact or question follow-up job",
    )
    budget_context = require_runtime_budget_context(request_payload, owner="artifact or question follow-up job")
    runtime_scope_snapshot = require_runtime_scope_snapshot(request_payload, owner="artifact or question follow-up job")
    ownership = await mark_processing(job_id)
    if ownership is None:
        logger.info(
            "Skipping artifact goal follow-up job because it is not queued",
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(
        ownership=ownership, role="artifact_goal", stop_event=heartbeat_stop
    )
    try:
        resolved_tenant_id = require_non_empty_str(tenant_id, "tenant_id")
        resolved_user_id = require_non_empty_str(user_id, "user_id")
        set_full_context(
            bearer_token=None,
            auth_principal=build_internal_proxy_principal(
                tenant_id=resolved_tenant_id,
                user_id=resolved_user_id,
                runtime_budget_context=budget_context,
                runtime_scope_snapshot=runtime_scope_snapshot,
            ),
        )
        operation = require_non_empty_str(request_payload.get("operation"), "operation")
        if operation == ARTIFACT_ACTION_FOLLOW_UP_OPERATION:
            summary = request_payload.get("summary")
            if not isinstance(summary, dict):
                raise ValueError("summary must be a JSON object")
            raw_knowledge_base_scope = request_payload.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY)
            knowledge_base_scope = (
                KnowledgeBaseScopeProjection.from_payload(raw_knowledge_base_scope)
                if raw_knowledge_base_scope is not None
                else None
            )
            with runtime_model_policy_overlay_scope(model_policy_overlay):
                await trigger_artifact_action_follow_up(
                    conversation_id=require_non_empty_str(request_payload.get("conversation_id"), "conversation_id"),
                    artifact_id=require_non_empty_str(request_payload.get("artifact_id"), "artifact_id"),
                    artifact_type=require_non_empty_str(request_payload.get("artifact_type"), "artifact_type"),
                    label=require_non_empty_str(request_payload.get("label"), "label"),
                    action_name=require_non_empty_str(request_payload.get("action_name"), "action_name"),
                    event_id=require_non_empty_str(request_payload.get("event_id"), "event_id"),
                    artifact_action_part_id=require_non_empty_str(
                        request_payload.get(ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY), ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY
                    ),
                    summary=summary,
                    seed_part_id=require_non_empty_str(request_payload.get("seed_part_id"), "seed_part_id"),
                    knowledge_base_scope=knowledge_base_scope,
                )
        elif operation == GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION:
            raw_knowledge_base_scope = request_payload.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY)
            knowledge_base_scope = (
                KnowledgeBaseScopeProjection.from_payload(raw_knowledge_base_scope)
                if raw_knowledge_base_scope is not None
                else None
            )
            with runtime_model_policy_overlay_scope(model_policy_overlay):
                await trigger_goal_progress_after_artifact_action(
                    conversation_id=require_non_empty_str(request_payload.get("conversation_id"), "conversation_id"),
                    artifact_action_part_id=require_non_empty_str(
                        request_payload.get(ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY), ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY
                    ),
                    knowledge_base_scope=knowledge_base_scope,
                )
        elif operation == QUESTION_ANSWER_FOLLOW_UP_OPERATION:
            with runtime_model_policy_overlay_scope(model_policy_overlay):
                await trigger_question_answer_follow_up(
                    conversation_id=require_non_empty_str(request_payload.get("conversation_id"), "conversation_id"),
                    request_id=require_non_empty_str(request_payload.get("request_id"), "request_id"),
                )
        else:
            raise ValueError(f"Unsupported root follow-up operation {operation!r}")

        completed = await mark_completed(ownership)
        if not completed:
            current = await get_status(job_id)
            logger.warning(
                "Artifact goal follow-up job completed work but terminal status did not advance",
                extra={
                    "job_id": job_id,
                    "tenant_id": tenant_id,
                    "current_status": current.get("status") if current else None,
                },
            )
    except GoalBackgroundRunInFlightError as exc:
        retry_outcome = await _retry_goal_background_run_conflict(ownership, exc)
        if retry_outcome is RetryProcessingOutcome.REQUEUED:
            return
        if retry_outcome is RetryProcessingOutcome.CLAIM_LOST:
            return
        if operation == GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION:
            from framework.artifacts.follow_up import record_artifact_goal_progress_busy_failure

            busy_snapshot = await record_artifact_goal_progress_busy_failure(
                conversation_id=require_non_empty_str(request_payload.get("conversation_id"), "conversation_id"),
                artifact_action_part_id=require_non_empty_str(
                    request_payload.get(ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY),
                    ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY,
                ),
            )
            if busy_snapshot is None:
                raise RuntimeError("Artifact goal progress busy checkpoint was not recorded") from exc
        elif operation == QUESTION_ANSWER_FOLLOW_UP_OPERATION:
            await fail_question_answer_follow_up_run(
                request_id=require_non_empty_str(request_payload.get("request_id"), "request_id"),
                error=str(exc),
            )
        await mark_failed(ownership, str(exc))
    except BatchJobClaimLost:
        return
    except Exception as exc:
        logger.error(
            "Artifact goal follow-up job failed",
            exc_info=True,
            extra={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        await mark_failed(ownership, str(exc))
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        clear_context()


def _single_result(success: bool, result: Any, *, status: str | None = None) -> list[dict[str, Any]]:
    record = {
        "index": 0,
        "success": success,
        "result": result,
        "error": None if success or status == "cancelled" else str(result),
    }
    if status is not None:
        record["status"] = status
    return [record]


async def _persist_background_interaction_event(
    *,
    conversation_id: str,
    root_call_id: str | None,
    job_id: str,
    role: str,
    event: Event,
) -> None:
    if event.type not in USER_INTERACTION_EVENT_TYPES or event.type == EventType.APPROVAL_PENDING:
        return
    interaction_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
    await ExecutionService.record_interaction_event(
        conversation_id=conversation_id,
        call_id=event.call_id,
        root_call_id=root_call_id,
        event_type=event.type.value,
        payload=event.interaction_content,
        seq=interaction_seq,
        parent_call_id=event.call_id,
        background=True,
        part_id=f"bg_interaction_{event.call_id}_{interaction_seq}",
        extra_metadata=event.metadata.additional_data if event.metadata is not None else None,
    )
    try:
        await _sync_background_interaction_marker(
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            job_id=job_id,
            role=role,
            event=event,
        )
    except Exception as exc:  # noqa: BLE001 — marker projection is best-effort
        logger.warning(
            f"Failed to sync background {role} interaction marker",
            data={"job_id": job_id, "event_type": event.type.value, "error": str(exc)},
        )


def _background_interaction_marker_id(conversation_id: str, kind: str, request_id: str) -> str:
    key = f"{conversation_id}:{kind}:{request_id}"
    return f"cm_{kind}_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:24]}"


def _background_event_request_id(event: Event) -> str:
    return event.interaction_content["id"]


def _background_interaction_marker_kind(event_type: EventType) -> str:
    return "needs_approval" if event_type in _APPROVAL_INTERACTION_EVENT_TYPES else "needs_reply"


async def _sync_background_interaction_marker(
    *,
    conversation_id: str,
    root_call_id: str | None,
    job_id: str,
    role: str,
    event: Event,
) -> None:
    """Project background approval/question events into filterable conversation markers."""
    request_id = _background_event_request_id(event)

    if event.type in {
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_ESCALATED,
        EventType.APPROVAL_PENDING,
        EventType.QUESTION_REQUIRED,
    }:
        kind = _background_interaction_marker_kind(event.type)
        source_type = "approval_request" if kind == "needs_approval" else "question_request"
        marker_id = _background_interaction_marker_id(conversation_id, kind, request_id)
        marker_value = {
            "request_id": request_id,
            "call_id": event.call_id,
            "parent_call_id": event.parent_call_id,
            "root_call_id": root_call_id or event.root_call_id,
            "background": True,
            "job_id": job_id,
            "role": role,
        }
        if event.type == EventType.APPROVAL_ESCALATED or (
            event.type == EventType.APPROVAL_PENDING and event.interaction_content.get("escalated") is True
        ):
            marker_value["escalated"] = True
        existing = await ConversationService.get_marker(marker_id)
        if existing is None:
            await ConversationService.create_marker(
                conversation_id=conversation_id,
                user_id=get_user_id(),
                kind=kind,
                source_type=source_type,
                source_id=request_id,
                value=marker_value,
                marker_id=marker_id,
            )
        elif not (existing.state == "active" and existing.value == marker_value and existing.resolved_at is None):
            await ConversationService.update_marker(
                marker_id,
                state="active",
                value=marker_value,
            )
        return

    kind = _background_interaction_marker_kind(event.type)
    marker_id = _background_interaction_marker_id(conversation_id, kind, request_id)
    await ConversationService.resolve_marker(marker_id)


async def _consume_background_runner_events(
    *,
    runner: AsyncIterator[Event],
    conversation_id: str | None,
    root_call_id: str | None,
    job_id: str,
    role: str,
    tool_call_id: str,
    interaction_state_changes: asyncio.Queue[tuple[str, bool]] | None = None,
) -> tuple[Any, str]:
    background_result: Any = None
    status = "completed"
    async for event in runner:
        if interaction_state_changes is not None and event.type in (
            USER_INTERACTION_WAIT_START_EVENTS | USER_INTERACTION_WAIT_TERMINAL_EVENTS
        ):
            interaction_key = _background_event_request_id(event)
            interaction_state_changes.put_nowait((interaction_key, event.type in USER_INTERACTION_WAIT_START_EVENTS))
        if conversation_id and event.type in USER_INTERACTION_EVENT_TYPES:
            try:
                if role == "sub-agent" and event.call_id != tool_call_id:
                    await _sync_background_interaction_marker(
                        conversation_id=conversation_id,
                        root_call_id=root_call_id,
                        job_id=job_id,
                        role=role,
                        event=event,
                    )
                else:
                    await _persist_background_interaction_event(
                        conversation_id=conversation_id,
                        root_call_id=root_call_id,
                        job_id=job_id,
                        role=role,
                        event=event,
                    )
            except Exception as exc:  # noqa: BLE001 — interaction projection is best-effort
                logger.error(
                    f"Failed to project background {role} interaction event",
                    data={"job_id": job_id, "event_type": event.type.value, "error": str(exc)},
                )
        if event.call_id not in {tool_call_id, root_call_id}:
            continue
        terminal_metadata = event.metadata.additional_data if event.metadata else {}
        if (
            event.type == EventType.END
            and status == "failed"
            and terminal_outcome_from_metadata(terminal_metadata)[0] is None
        ):
            continue
        if event.type == EventType.ERROR or (event.type == EventType.END and isinstance(event.content, dict)):
            background_result = (
                event.content if event.type == EventType.ERROR else get_full_tool_result(event.content.get("result"))
            )
            if event.type == EventType.ERROR:
                diagnostics = summarize_llm_stream_diagnostics(terminal_metadata.get("llm_stream_diagnostics"))
                if diagnostics and isinstance(background_result, dict):
                    background_result = {**background_result, "llm_stream_diagnostics": diagnostics}
            terminal_outcome, metadata_status = terminal_outcome_from_metadata(terminal_metadata)
            if terminal_outcome is not None:
                if role == "sub-agent":
                    background_result = sub_agent_result_for_parent(background_result)
                background_result = {
                    **(background_result if isinstance(background_result, dict) else {"result": background_result}),
                    "terminal_outcome": terminal_outcome,
                    **{key: terminal_metadata[key] for key in TERMINAL_DETAIL_KEYS if key in terminal_metadata},
                }
            status = metadata_status or (
                "failed"
                if event.type == EventType.ERROR
                or (isinstance(background_result, dict) and background_result.get("success") is False)
                else "completed"
            )
    return background_result, status


def _validate_sub_agent_approval_arguments(
    sub_agent: Any,
    *,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    try:
        return validate_pydantic_arguments_preserving_explicit_nulls(sub_agent.args_schema, arguments)
    except ValidationError as exc:
        raise ToolExecutionError(
            message=redact_text(f"Approved argument changes for sub-agent '{tool_name}' are invalid: {exc}"),
            tool_name=tool_name,
            inputs=redact_value(arguments),
            execution_id=f"approve_{tool_name}",
            is_retryable=False,
            error_type="APPROVAL_ARGUMENT_VALIDATION",
        ) from exc


def _stored_sub_agent_arguments(sub_agent: Any, *, tool_name: str, raw_args: str) -> dict[str, Any]:
    """The arguments a queued sub-agent job was dispatched with, as the sub-agent's tool schema accepts them.

    A job or a continued attempt stored before ``model``, ``reasoning`` and ``include_reasoning`` were caller-only
    can carry them in its arguments. They are left out here: the run takes its model and reasoning from the job's
    saved configuration. Arguments an approver edits are validated as supplied.
    """
    caller_only_field_names = sub_agent.control_field_names - sub_agent.args_schema.model_fields.keys()
    tool_args = parse_tool_input_to_args(tool_name=tool_name, raw_input=raw_args)
    return {name: value for name, value in tool_args.items() if name not in caller_only_field_names}


def _apply_sub_agent_controls(
    *,
    sub_agent: Any,
    tool_args: dict[str, Any],
    runner_kwargs: dict[str, Any],
) -> None:
    """Apply explicit tool-call controls over queued execution options."""

    active_fields = getattr(sub_agent, "control_field_names", frozenset())
    overrides = resolve_sub_agent_tool_overrides(tool_args, active_fields)
    supplied = overrides.supplied_fields
    if "temperature" in supplied:
        runner_kwargs["temperature"] = overrides.temperature
    if "completion_mode" in supplied:
        expected = runner_kwargs.get("completion_mode", "automatic")
        if overrides.completion_mode != expected:
            raise ValueError("completion_mode cannot change after background dispatch")
        runner_kwargs["completion_mode"] = overrides.completion_mode
    if "voice" in supplied:
        runner_kwargs["voice"] = overrides.voice
    if "style" in supplied:
        runner_kwargs["style"] = overrides.style
    if "verbosity" in supplied:
        runner_kwargs["verbosity"] = overrides.verbosity


async def _approved_sub_agent_runner(
    *,
    sub_agent: Any,
    approval_config: ApprovalConfig,
    raw_args: str,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str,
    root_call_id: str | None,
    cancellation_token: asyncio.Event,
    runner_kwargs: dict[str, Any],
    parent_agent_id: str | None = None,
    expected_relationship_fingerprints: dict[str, str] | None = None,
    unattended: bool,
) -> AsyncIterator[Event]:
    tool_args = _stored_sub_agent_arguments(sub_agent, tool_name=tool_name, raw_args=raw_args)
    tool_args = _validate_sub_agent_approval_arguments(sub_agent, tool_name=tool_name, arguments=tool_args)
    approval_context = ExecutionContext(
        call_id=tool_call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        stream=False,
        verbose=False,
        conversation_id=conversation_id,
        message_id=message_id,
        cancellation_token=cancellation_token,
        user_id=get_user_id(),
    )
    display_metadata = sub_agent.get_display_metadata() if hasattr(sub_agent, "get_display_metadata") else {}
    async for event in handle_executable_approval_workflow(
        tool_id=getattr(sub_agent, "id", tool_name),
        tool_name=tool_name,
        arguments=tool_args,
        description=getattr(sub_agent, "description", None),
        approval_config=approval_config,
        context=approval_context,
        agent_name=None,
        interactive=False,
        display_metadata=display_metadata,
        validate_modified_arguments=lambda updated: _validate_sub_agent_approval_arguments(
            sub_agent,
            tool_name=tool_name,
            arguments=updated,
        ),
        unattended=unattended,
    ):
        yield event
        terminal_event = approval_terminal_event_from_event(
            event,
            call_id=tool_call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            metadata=event.metadata,
        )
        if terminal_event is not None:
            yield terminal_event
            return

    if "blocking" in getattr(sub_agent, "control_field_names", frozenset()):
        tool_args["blocking"] = False
    _apply_sub_agent_controls(
        sub_agent=sub_agent,
        tool_args=tool_args,
        runner_kwargs=runner_kwargs,
    )
    # The request is the replay source for explicit continuations. Save the
    # approved handoff before running so a successor cannot restore rejected input.
    if conversation_id is not None:
        db = await get_database()
        updated = await db.update_conversation_part(
            build_execution_part_id(conversation_id, tool_call_id), {"input_data": tool_args}
        )
        if updated is None:
            raise RuntimeError(f"Sub-agent execution request {tool_call_id!r} is missing")
    approved_raw_args = json.dumps(tool_args, ensure_ascii=False)
    child_id = getattr(sub_agent, "_db_agent_id", None) or getattr(sub_agent, "id", None)
    if parent_agent_id is not None and child_id is None:
        raise RuntimeError(f"Sub-agent '{tool_name}' has no resolvable agent id")
    execution_guard_context = (
        execution_start_guard(
            parent_agent_id=parent_agent_id,
            child_agent_ids={str(child_id)},
            expected_relationship_fingerprints=expected_relationship_fingerprints,
        )
        if parent_agent_id is not None and child_id is not None
        else None
    )
    if execution_guard_context is None:
        async for event in sub_agent.execute_as_tool(message=approved_raw_args, **runner_kwargs):
            yield event
        return
    async with execution_guard_context:
        async for event in sub_agent.execute_as_tool(message=approved_raw_args, **runner_kwargs):
            yield event


async def _await_background_runner_result(
    *,
    runner: Any,
    conversation_id: str | None,
    root_call_id: str | None,
    job_id: str,
    role: str,
    tool_call_id: str,
    cancellation_token: asyncio.Event,
    timeout_seconds: float,
) -> tuple[Any, str]:
    interaction_state_changes: asyncio.Queue[tuple[str, bool]] = asyncio.Queue()
    runner_task = asyncio.create_task(
        _consume_background_runner_events(
            runner=runner,
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            job_id=job_id,
            role=role,
            tool_call_id=tool_call_id,
            interaction_state_changes=interaction_state_changes,
        )
    )
    cancel_task = asyncio.create_task(cancellation_token.wait())
    interaction_state_task = asyncio.create_task(interaction_state_changes.get())
    pending_interactions: set[str] = set()
    remaining_timeout = timeout_seconds
    budget_updated_at = monotonic()
    try:
        while True:
            waiting_for_user = bool(pending_interactions)
            done, _pending = await asyncio.wait(
                {runner_task, cancel_task, interaction_state_task},
                timeout=None if waiting_for_user else max(0.0, remaining_timeout),
                return_when=asyncio.FIRST_COMPLETED,
            )
            now = monotonic()
            remaining_timeout = _remaining_execution_timeout(
                remaining_timeout,
                elapsed=now - budget_updated_at,
                waiting_for_user=waiting_for_user,
            )
            budget_updated_at = now

            if runner_task in done:
                return await runner_task
            if cancel_task in done:
                runner_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await runner_task
                raise OperationCancelled(tool_call_id, cancellation_token=cancellation_token)
            if interaction_state_task in done:
                interaction_key, is_pending = interaction_state_task.result()
                if is_pending:
                    pending_interactions.add(interaction_key)
                else:
                    pending_interactions.discard(interaction_key)
                interaction_state_task = asyncio.create_task(interaction_state_changes.get())
                continue

            runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner_task
            raise asyncio.TimeoutError
    finally:
        cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_task
        interaction_state_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await interaction_state_task
        if not runner_task.done():
            runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner_task


def _remaining_execution_timeout(
    remaining_timeout: float,
    *,
    elapsed: float,
    waiting_for_user: bool,
) -> float:
    if waiting_for_user:
        return remaining_timeout
    return max(0.0, remaining_timeout - elapsed)


async def _heartbeat_processing_lease(
    *,
    ownership: BatchJobOwnership,
    role: str,
    stop_event: asyncio.Event,
    protected_task: asyncio.Task[Any],
    interval_seconds: float | None = None,
) -> None:
    """Keep a claim alive and stop its work as soon as ownership is lost."""
    job_id = ownership.job_id
    interval = interval_seconds or ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS
    while True:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            return
        except asyncio.TimeoutError:
            try:
                refreshed = await refresh_processing_lease(ownership)
            except Exception as exc:  # noqa: BLE001 - heartbeat failure should not kill the running job
                logger.warning(
                    f"Failed to refresh background {role} job processing lease",
                    extra={"job_id": job_id, "error": str(exc)},
                )
                if utc_now_aware() >= ownership.lease_expires_at:
                    protected_task.cancel()
                    return
                continue
            if not refreshed:
                logger.warning(
                    f"Background {role} job processing lease was not refreshed",
                    extra={"job_id": job_id},
                )
                # A completed or failed row is this run's own finished work. A
                # cancelled row is a stop request (a stop that could not reach
                # the run's cancellation token cancels the row instead), so the
                # run halts here unless it is already finishing on its own.
                current = await get_status(job_id)
                current_status = str(current["status"]) if current else None
                if not stop_event.is_set() and (
                    current_status is None
                    or current_status == "cancelled"
                    or not is_terminal_async_job_status(current_status)
                ):
                    protected_task.cancel()
                return
            ownership = refreshed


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


async def _finalize_background_job(
    *,
    ownership: BatchJobOwnership,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    role: str,
    success: bool,
    producer_outcome: Literal["completed", "failed"] | None,
    background_result: Any,
    terminal_status: str | None = None,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
) -> None:
    job_id = ownership.job_id
    output_data = background_result_output_data(background_result)
    terminal_status = terminal_status or (
        "cancelled" if is_cancelled_background_result(background_result) else ("completed" if success else "failed")
    )
    is_cancelled = terminal_status == "cancelled"
    terminal_error = None if terminal_status != "failed" else str(background_result)

    if not conversation_id:
        terminal_applied = False
        if is_cancelled:
            try:
                terminal_applied = await mark_cancelled(job_id, "Operation cancelled by user request")
            except (ConnectionError, TimeoutError, ValueError, TypeError, RuntimeError) as exc:
                logger.error(
                    f"Failed to mark background {role} job cancelled",
                    extra={"job_id": job_id, "error": str(exc)},
                )
        elif terminal_status == "completed":
            try:
                terminal_applied = await mark_completed(ownership)
            except (ValueError, TypeError, RuntimeError) as exc:
                logger.error(
                    f"Failed to mark background {role} job completed",
                    extra={"job_id": job_id, "error": str(exc)},
                )
        else:
            try:
                terminal_applied = await mark_failed(ownership, str(background_result))
            except (ConnectionError, TimeoutError, ValueError, TypeError, RuntimeError) as exc:
                logger.error(
                    f"Failed to mark background {role} job failed",
                    extra={"job_id": job_id, "error": str(exc)},
                )
        if not terminal_applied:
            current = await get_status(job_id)
            current_status = current.get("status") if current else None
            if current_status == "cancelled":
                logger.info(
                    f"Skipping background {role} finalization because job is already cancelled",
                    extra={"job_id": job_id, "tool_call_id": tool_call_id},
                )
            else:
                logger.warning(
                    f"Skipping background {role} finalization because terminal status did not advance",
                    extra={"job_id": job_id, "tool_call_id": tool_call_id, "current_status": current_status},
                )
        return

    request_part_id = build_execution_part_id(conversation_id, tool_call_id)
    display_label = None
    try:
        db = await get_database()
    except (ConnectionError, TimeoutError, ValueError, TypeError, RuntimeError, SQLAlchemyError) as exc:
        logger.error(
            f"Failed to finalize background {role} job",
            extra={
                "job_id": job_id,
                "conversation_id": conversation_id,
                "tool_call_id": tool_call_id,
                "error": str(exc),
            },
        )
        return
    try:
        request_part = await db.get_conversation_part(request_part_id)
        if request_part:
            display_metadata = request_part.display_metadata or {}
            display_label = display_metadata.get("label") or display_metadata.get("display_name")
    except Exception as exc:  # noqa: BLE001 - display label lookup must not block durable follow-up enqueue
        logger.warning(
            f"Failed to load display metadata for background {role} follow-up",
            data={"job_id": job_id, "tool_call_id": tool_call_id, "error": str(exc)},
        )

    follow_up_payload = None
    if not is_cancelled:
        follow_up_payload = build_background_completion_follow_up_payload(
            job_id=job_id,
            conversation_id=conversation_id,
            role=role,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            success=success,
            result=background_result,
            trigger_display=f"{display_label} completed" if display_label else f"Background {role} completed",
            knowledge_base_scope=knowledge_base_scope,
        )

    terminal_applied = False
    outbox_id: str | None = None
    subtree_stop: tuple[str, dict[str, Any], str, str] | None = None
    try:
        async with db.async_session_factory() as session:
            try:
                await lock_processing_claim_in_session(session, ownership)
                completed_part = await ExecutionService.complete_execution_part(
                    part_id=request_part_id,
                    output_data=output_data,
                    error_info=output_data if terminal_status == "failed" else None,
                    status=terminal_status,
                    extra_metadata=background_result_extra_metadata(background_result),
                    session=session,
                )
                if completed_part is None:
                    raise ValueError(f"Background {role} execution part not found: {tool_call_id}")
                if follow_up_payload is not None:
                    outbox_id = await enqueue_outbox_in_session(
                        session,
                        HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP,
                        follow_up_payload,
                    )
                terminal_applied = await mark_async_job_terminal_in_session(
                    session,
                    ownership=ownership,
                    status=terminal_status,
                    producer_outcome=producer_outcome,
                    error=terminal_error,
                )
                if not terminal_applied:
                    raise BatchJobClaimLost("Background producer lost its claim before terminal commit")
                if role == "sub-agent" and terminal_status in {"failed", "cancelled"}:
                    # A manager that did not complete must not leave its own background work running.
                    tenant_id = require_non_empty_str(get_current_tenant(), "tenant_id")
                    user_id = require_non_empty_str(get_user_id(), "user_id")
                    if is_cancelled:
                        await enqueue_cancelled_child_notice_in_session(session, job_id=job_id, user_id=user_id)
                    subtree_job_id, subtree_payload = await enqueue_subtree_cancellation_job_in_session(
                        session,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        conversation_id=conversation_id,
                        parent_call_id=tool_call_id,
                    )
                    subtree_stop = (subtree_job_id, subtree_payload, tenant_id, user_id)
                await session.commit()
            except Exception:
                await session.rollback()
                raise
    except (ConnectionError, TimeoutError, ValueError, TypeError, RuntimeError, SQLAlchemyError) as exc:
        logger.error(
            f"Failed to finalize background {role} job",
            extra={
                "job_id": job_id,
                "conversation_id": conversation_id,
                "tool_call_id": tool_call_id,
                "error": str(exc),
            },
        )
        return

    if not terminal_applied:
        current = await get_status(job_id)
        current_status = current.get("status") if current else None
        if current_status == "cancelled":
            logger.info(
                f"Skipping background {role} finalization because job is already cancelled",
                extra={"job_id": job_id, "tool_call_id": tool_call_id},
            )
        else:
            logger.warning(
                f"Skipping background {role} finalization because terminal status did not advance",
                extra={"job_id": job_id, "tool_call_id": tool_call_id, "current_status": current_status},
            )
        return

    try:
        await notify_conversation_stream_changed(conversation_id)
    except (ConnectionError, TimeoutError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning(
            f"Failed to notify conversation stream after background {role} completion",
            extra={"job_id": job_id, "conversation_id": conversation_id, "error": str(exc)},
        )

    try:
        await ConversationService.clear_last_response_id(conversation_id)
    except (ValueError, TypeError, RuntimeError) as exc:
        logger.warning(
            f"Failed to clear stale last_response_id after background {role} completion",
            extra={"job_id": job_id, "conversation_id": conversation_id, "error": str(exc)},
        )

    if subtree_stop is not None:
        subtree_job_id, subtree_payload, tenant_id, user_id = subtree_stop
        schedule_subtree_cancellation(subtree_job_id, subtree_payload, tenant_id=tenant_id, user_id=user_id)

    if outbox_id is not None and follow_up_payload is not None:
        try:
            schedule_outbox_apply(outbox_id, HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, follow_up_payload)
        except (ValueError, TypeError, RuntimeError) as exc:
            logger.warning(
                f"Failed to schedule background {role} follow-up outbox apply",
                extra={"job_id": job_id, "conversation_id": conversation_id, "error": str(exc)},
            )


async def _execute_background_job(
    *,
    job_id: str,
    runner: Any,
    role: str,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    root_call_id: str | None,
    cancellation_token: asyncio.Event,
    timeout_seconds: float,
    completion_mode: str = "automatic",
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
) -> None:
    """Shared lifecycle for background tool and sub-agent jobs.

    Handles: mark_processing, run → await result, save_results,
    error/cancel/timeout handling, _finalize_background_job, deregister_call.
    """
    background_result: Any = None
    success = False
    background_terminal_status: str | None = None
    scheduler_cancelled = False
    delegation_parked = False
    delegation_parked_kind: str | None = None
    delegation_resume_unavailable = False
    normal_producer_phase = True
    heartbeat_stop = asyncio.Event()
    heartbeat_task: asyncio.Task[None] | None = None
    try:
        ownership = await mark_processing(job_id)
    except (ValueError, TypeError, RuntimeError):
        logger.warning(f"mark_processing raised for {role} job {job_id}; cleaning up", exc_info=True)
        with contextlib.suppress(Exception):
            if hasattr(runner, "aclose"):
                await runner.aclose()
        await deregister_call(job_id)
        return
    if ownership is None:
        with contextlib.suppress(Exception):
            if hasattr(runner, "aclose"):
                await runner.aclose()
        await deregister_call(job_id)
        logger.info(
            f"Skipping background {role} job because job is not queued",
            extra={"job_id": job_id, "tool_call_id": tool_call_id},
        )
        return
    with detached_root_turn(), job_claim_scope(ownership):
        if cancellation_token.is_set() and cancelled_outcome(cancellation_token) == TERMINAL_OUTCOME_INCOMPLETE:
            # Fail-closed registration: run only once remote Stop can observe this job.
            with contextlib.suppress(Exception):
                if hasattr(runner, "aclose"):
                    await runner.aclose()
            try:
                await defer_processing_job(
                    ownership, "Cancellation registration unavailable", delay_seconds=BACKGROUND_JOB_DEFER_SECONDS
                )
            finally:
                await deregister_call(job_id)
            return
        try:
            # The job has just been claimed and nothing runs between here and the
            # runner, so this is when the work begins. The request row's
            # ``started_at`` is still queue-entry time from dispatch; leaving it
            # there makes ``duration_ms`` the queue wait plus the work.
            if conversation_id:
                await ExecutionService.begin_queued_execution_part(
                    build_execution_part_id(conversation_id, tool_call_id), started_at=utc_now_naive()
                )
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Failed to mark {role} job as running (tool_call_id={tool_call_id}): {e}")
        heartbeat_task = _start_processing_lease_heartbeat(ownership=ownership, role=role, stop_event=heartbeat_stop)
        result_records: list[dict[str, Any]] | None = None
        try:
            try:
                resume_state = None
                execution_timeout = timeout_seconds
                if completion_mode == "parent_review":
                    from framework.batch.completion_review import start_review_attempt

                    review_resume, execution_timeout = await start_review_attempt(
                        ownership, timeout_seconds=timeout_seconds
                    )
                    resume_state = review_resume
                else:
                    review_resume = None
                event_resume = None
                if ownership.has_native_event_wait:
                    from framework.services.delegation_events import prepare_delegation_event_resume

                    event_resume = await prepare_delegation_event_resume(ownership)
                if event_resume is not None and completion_mode == "parent_review":
                    resume_state = DelegationResumeState(
                        ownership.job_id,
                        ownership.token,
                        ownership.generation,
                        event_resume.turn_budget_checkpoint,
                        wait_request_part_id=event_resume.wait_request_part_id,
                        continuation_part_id=(
                            review_resume.continuation_part_id if review_resume is not None else None
                        ),
                    )
                elif event_resume is not None:
                    resume_state = event_resume
                async with (
                    asyncio.timeout(execution_timeout)
                    if ownership.has_native_event_wait or completion_mode == "parent_review"
                    else contextlib.nullcontext()
                ):
                    with delegation_resume_scope(resume_state):
                        background_result, background_status = await _await_background_runner_result(
                            runner=runner,
                            conversation_id=conversation_id,
                            root_call_id=root_call_id,
                            job_id=job_id,
                            role=role,
                            tool_call_id=tool_call_id,
                            cancellation_token=cancellation_token,
                            timeout_seconds=timeout_seconds,
                        )
                normal_producer_phase = background_status != "cancelled" and not (
                    isinstance(background_result, dict)
                    and background_result.get("terminal_outcome") == TERMINAL_OUTCOME_INCOMPLETE
                )
                if role == "sub-agent":
                    background_result = sub_agent_result_for_parent(background_result)
                tool_result_artifact_ids(background_result)
                success = background_status == "completed"
                background_terminal_status = background_status
                result_status = "cancelled" if background_status == "cancelled" else None
                if background_status == "failed":
                    logger.error(
                        f"Background {role} job failed via event stream",
                        extra={
                            "job_id": job_id,
                            "tool_call_id": tool_call_id,
                            "tool_name": tool_name,
                            "error_message": background_result.get("error_message")
                            if isinstance(background_result, dict)
                            else str(background_result),
                            "error_type": background_result.get("error_type")
                            if isinstance(background_result, dict)
                            else None,
                        },
                    )
                result_records = _single_result(success, background_result, status=result_status)
            except DelegationParked as exc:
                if exc.task_id != job_id:
                    raise ValueError("Native delegation park does not match the processing job") from exc
                scheduler_cancelled = True
                delegation_parked = True
                delegation_parked_kind = exc.continuation_kind
            except DelegationResumeUnavailable as exc:
                if exc.task_id != job_id or not ownership.has_native_event_wait:
                    raise ValueError("Native authorization deferral does not match the processing job") from exc
                scheduler_cancelled = True
                delegation_resume_unavailable = True
            except OperationCancelled as exc:
                normal_producer_phase = False
                background_terminal_status = execution_status_for_terminal_outcome(exc.terminal_outcome)
                background_result = {
                    "cancelled": background_terminal_status == "cancelled",
                    "status": background_terminal_status,
                    "terminal_outcome": exc.terminal_outcome,
                }
                try:
                    await save_results(
                        ownership,
                        _single_result(
                            False, background_result, status="cancelled" if background_result["cancelled"] else None
                        ),
                    )
                except (ConnectionError, TimeoutError, ValueError) as e:
                    logger.warning(f"Failed to save cancellation result for {role} job {job_id}: {e}")
            except asyncio.TimeoutError:
                background_terminal_status = "failed"
                background_result = {
                    "error_message": f"Background {role} job timed out after {int(timeout_seconds)} seconds",
                    "error_type": "TIMEOUT",
                    "timeout_seconds": timeout_seconds,
                    "terminal_outcome": TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
                }
                try:
                    await save_results(ownership, _single_result(False, background_result))
                except (ValueError, TypeError, RuntimeError) as e:
                    logger.warning(f"Failed to save timeout result for {role} job {job_id}: {e}")
            except asyncio.CancelledError:
                scheduler_cancelled = True
                logger.warning(
                    f"Background {role} job cancelled externally (CancelledError)",
                    extra={"job_id": job_id, "tool_call_id": tool_call_id, "tool_name": tool_name},
                )
                raise
            except BatchJobClaimLost:
                scheduler_cancelled = True
                return
            except Exception as exc:  # noqa: BLE001 - actual producer/result-shaping boundary, not persistence
                background_terminal_status = "failed"
                background_result = error_payload_from_exception(exc)
                if isinstance(exc, ToolExecutionError):
                    background_result["error_type"] = redact_text(exc.error_type)
                result_records = _single_result(False, background_result)
                result_records[0]["error"] = background_result["error_message"]
            if result_records is not None:
                await save_results(ownership, result_records)
        except BatchJobClaimLost:
            scheduler_cancelled = True
            return
        except BaseException:
            # A result-store failure must not finalize an unsaved in-memory
            # result. The existing stale-claim owner retains recovery authority.
            scheduler_cancelled = True
            raise
        finally:
            try:
                if hasattr(runner, "aclose"):
                    await runner.aclose()
            finally:
                heartbeat_stop.set()
                if heartbeat_task is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat_task
                await deregister_call(job_id)
            if not scheduler_cancelled:
                await _finalize_background_job(
                    ownership=ownership,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    conversation_id=conversation_id,
                    role=role,
                    success=success,
                    producer_outcome=(
                        background_terminal_status
                        if normal_producer_phase and background_terminal_status in {"completed", "failed"}
                        else None
                    ),
                    background_result=background_result,
                    terminal_status=background_terminal_status,
                    knowledge_base_scope=knowledge_base_scope,
                )

            elif delegation_parked:
                if delegation_parked_kind == "completion_review":
                    from framework.batch.completion_review import queue_drained_review_continuation

                    await queue_drained_review_continuation(ownership)
                else:
                    from framework.services.delegation_events import queue_drained_delegation_wait

                    await queue_drained_delegation_wait(ownership)
            elif delegation_resume_unavailable:
                from framework.batch.internal_wake_jobs import (
                    INTERNAL_WAKE_JOB_MAX_ATTEMPTS,
                    INTERNAL_WAKE_RETRY_BACKOFF_SECONDS,
                )

                retry = await retry_processing_job(
                    ownership,
                    "Native runtime scope authority is temporarily unavailable",
                    max_attempts=INTERNAL_WAKE_JOB_MAX_ATTEMPTS,
                    retry_backoff_seconds=INTERNAL_WAKE_RETRY_BACKOFF_SECONDS,
                    normal_producer_outcome="deferred",
                )
                if retry is RetryProcessingOutcome.EXHAUSTED:
                    failure = {
                        "error_type": "NATIVE_SCOPE_UNAVAILABLE",
                        "error_message": "Native runtime scope authorization exhausted its retry budget",
                    }
                    await save_results(ownership, _single_result(False, failure))
                    await _finalize_background_job(
                        ownership=ownership,
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        conversation_id=conversation_id,
                        role=role,
                        success=False,
                        producer_outcome="failed",
                        background_result=failure,
                        terminal_status="failed",
                        knowledge_base_scope=knowledge_base_scope,
                    )


async def process_sub_agent_job(
    job_id: str,
    *,
    sub_agent: Any,
    raw_args: str,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str,
    root_call_id: str | None,
    scoped_history: list[dict[str, Any]],
    depth: int,
    initial_seq: int | None = None,
    seq_block_end: int | None = None,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    reasoning: ReasoningConfig | dict[str, Any] | None = None,
    include_reasoning: bool | None = None,
    show_reasoning: bool | None = None,
    voice: str | None = None,
    style: str | None = None,
    verbosity: str | None = None,
    skip_initial_pending_injection_check: bool = False,
    user_turn_started_at: datetime | None = None,
    mcp_use_user_credential: bool = False,
    persist_trace_phases: bool = False,
    request_context: RuntimeContext | None = None,
    approval_config: ApprovalConfig | None = None,
    timeout_seconds: float = BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
    completion_mode: str = "automatic",
    parent_agent_id: str | None = None,
    expected_relationship_fingerprints: dict[str, str] | None = None,
) -> None:
    """Execute a queued background sub-agent job and persist terminal state."""
    cancellation_token = await register_call(job_id, require_distributed=True)
    try:
        if not isinstance(mcp_use_user_credential, bool):
            raise ValueError("mcp_use_user_credential must be a boolean")
        if type(persist_trace_phases) is not bool:
            raise ValueError("persist_trace_phases must be a boolean")
        model = normalize_supported_model_id(model, field_name="background sub-agent model override")
        runner_kwargs = {
            "call_id": tool_call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "completion_mode": completion_mode,
            "stream": False,
            "verbose": False,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "conversation_history": scoped_history,
            "depth": depth,
            "initial_seq": initial_seq,
            "seq_block_end": seq_block_end,
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "top_p": top_p,
            "frequency_penalty": frequency_penalty,
            "presence_penalty": presence_penalty,
            "reasoning": reasoning,
            "include_reasoning": include_reasoning,
            "show_reasoning": show_reasoning,
            "voice": voice,
            "style": style,
            "verbosity": verbosity,
            "skip_initial_pending_injection_check": skip_initial_pending_injection_check,
            "user_turn_started_at": user_turn_started_at,
            "mcp_use_user_credential": mcp_use_user_credential,
            "persist_trace_phases": persist_trace_phases,
            "request_context": request_context,
            "cancellation_token": cancellation_token,
        }
        if "blocking" in getattr(sub_agent, "control_field_names", frozenset()):
            runner_kwargs["blocking"] = False
        _apply_sub_agent_controls(
            sub_agent=sub_agent,
            tool_args=parse_tool_input_to_args(tool_name=tool_name, raw_input=raw_args),
            runner_kwargs=runner_kwargs,
        )
        if approval_config and approval_config.enabled:
            runner = _approved_sub_agent_runner(
                sub_agent=sub_agent,
                approval_config=approval_config,
                raw_args=raw_args,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                conversation_id=conversation_id,
                message_id=message_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                cancellation_token=cancellation_token,
                runner_kwargs=runner_kwargs,
                parent_agent_id=parent_agent_id,
                expected_relationship_fingerprints=expected_relationship_fingerprints,
                unattended=request_context is not None and request_context.automated,
            )
        else:
            runner = sub_agent.execute_as_tool(
                message=raw_args,
                **runner_kwargs,
            )
            if parent_agent_id is not None:
                child_id = getattr(sub_agent, "_db_agent_id", None) or getattr(sub_agent, "id", None)
                if child_id is None:
                    raise RuntimeError(f"Sub-agent '{tool_name}' has no resolvable agent id")
                unguarded_runner = runner

                async def _guarded_runner() -> AsyncIterator[Event]:
                    async with execution_start_guard(
                        parent_agent_id=parent_agent_id,
                        child_agent_ids={str(child_id)},
                        expected_relationship_fingerprints=expected_relationship_fingerprints,
                    ):
                        async for event in unguarded_runner:
                            yield event

                runner = _guarded_runner()
    except Exception:
        await deregister_call(job_id)
        raise
    execution_kwargs: dict[str, Any] = {}
    if request_context is not None and request_context.knowledge_base_scope is not None:
        execution_kwargs["knowledge_base_scope"] = request_context.knowledge_base_scope
    await _execute_background_job(
        job_id=job_id,
        runner=runner,
        role="sub-agent",
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        conversation_id=conversation_id,
        root_call_id=root_call_id,
        cancellation_token=cancellation_token,
        timeout_seconds=timeout_seconds,
        completion_mode=completion_mode,
        **execution_kwargs,
    )


async def process_tool_job(
    job_id: str,
    *,
    tool_obj: Any,
    raw_args: str,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str,
    root_call_id: str | None,
    runtime_snapshot: ToolRuntimeSnapshot,
    approval_config_override: Any = None,
    has_approval_config_override: bool = False,
    locked_arguments: Mapping[str, Any] | None = None,
    filled_arguments: Mapping[str, Any] | None = None,
    persist_trace_phases: bool = False,
    timeout_seconds: float = BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
    tool_assignment_agent_id: str | None = None,
    expected_tool_fingerprints: dict[str, str] | None = None,
) -> None:
    """Execute a queued background tool job and persist terminal state."""
    cancellation_token = await register_call(job_id, require_distributed=True)
    try:
        if type(persist_trace_phases) is not bool:
            raise ValueError("persist_trace_phases must be a boolean")
        run_kwargs: dict[str, Any] = {
            "input": raw_args,
            "call_id": tool_call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "stream": False,
            "verbose": False,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "runtime": build_tool_runtime_context(
                call_id=tool_call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                conversation_id=conversation_id,
                message_id=message_id,
                agent_id=tool_assignment_agent_id,
                cancellation_token=cancellation_token,
                request_context=runtime_snapshot.to_request_context(),
                mcp_use_user_credential=runtime_snapshot.client.mcp_use_user_credential,
            ),
            "cancellation_token": cancellation_token,
            "persist_trace_phases": persist_trace_phases,
        }
        if conversation_id and persist_trace_phases:
            # The tool's context persists its trace phases with its own seqs,
            # so it writes from a block it owns, never from 0.
            run_kwargs["initial_seq"], run_kwargs["seq_block_end"] = await reserve_owned_seq_block(conversation_id)
        if has_approval_config_override:
            run_kwargs["approval_config_override"] = approval_config_override
        if locked_arguments:
            run_kwargs["locked_arguments"] = locked_arguments
        if filled_arguments is not None:
            # The values the dispatching turn recorded for this call; a job queued without them resolves its own.
            run_kwargs["filled_arguments"] = filled_arguments
        if tool_assignment_agent_id is not None:
            run_kwargs["execution_guard"] = execution_guard(
                agent_id=tool_assignment_agent_id,
                tool_names={tool_name},
                expected_tool_fingerprints=expected_tool_fingerprints,
            )
        runner = tool_obj.run(**run_kwargs)
    except Exception:
        await deregister_call(job_id)
        raise
    execution_kwargs: dict[str, Any] = {}
    if runtime_snapshot.resources.knowledge_base_scope is not None:
        execution_kwargs["knowledge_base_scope"] = runtime_snapshot.resources.knowledge_base_scope
    await _execute_background_job(
        job_id=job_id,
        runner=runner,
        role="tool",
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        conversation_id=conversation_id,
        root_call_id=root_call_id,
        cancellation_token=cancellation_token,
        timeout_seconds=timeout_seconds,
        **execution_kwargs,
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
    *, job_id: str, tenant_id: str, operation: str, request_payload: dict[str, Any]
) -> tuple[BudgetContext, RuntimeScopeSnapshot | None, str]:
    """Restore the verified funding and scope snapshots, never the worker's ambient context."""
    job = await get_status(job_id)
    if job is None:
        raise ValueError("KB job is missing")
    metadata = job["metadata"]
    if (
        metadata["tenant_id"] != tenant_id
        or metadata["operation"] != operation
        or metadata["config"]["kb_id"] != request_payload.get("kb_id")
    ):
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
    user_id = require_non_empty_str(job.get("created_by_user_id"), "user_id")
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
    from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
    from framework.knowledge.knowledge_base import KnowledgeBase
    from framework.knowledge.source_files import (
        SourceGenerationConflict,
        SourceIngestItem,
        SourceProcessingFailure,
        begin_source_processing,
        fail_source_processing,
    )

    set_current_tenant(tenant_id)
    set_tenant_context(tenant_id)
    ownership = await mark_processing(job_id)
    if ownership is None:
        logger.info(
            "Skipping KB ingest job because job is not queued",
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
        return
    heartbeat_stop = asyncio.Event()
    heartbeat_task = _start_processing_lease_heartbeat(ownership=ownership, role="kb_ingest", stop_event=heartbeat_stop)
    principal_token = None

    try:
        context, runtime_scope_snapshot, user_id = await _kb_job_budget_context(
            job_id=job_id, tenant_id=tenant_id, operation="kb_ingest", request_payload=request_payload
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
                await kb.initialize(load_source=False)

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
                source_records = {}
                if any("source_version" in item.data for item in pending_items):
                    admitted_items = [
                        SourceIngestItem.model_validate_json(json.dumps(item.data)) for item in pending_items
                    ]
                    versions = [item.source_version for item in admitted_items]
                    try:
                        records = await begin_source_processing(
                            kb_id=uuid.UUID(kb.id),
                            versions=versions,
                            processing_fingerprint=build_kb_cache_fingerprint(kb),
                            job_ownership=ownership,
                        )
                    except SourceGenerationConflict as exc:
                        await fail_source_processing(
                            kb_id=uuid.UUID(kb.id),
                            job_ownership=ownership,
                            failures=[
                                SourceProcessingFailure(
                                    document_id=version.document_id,
                                    generation=version.generation,
                                    error_message=f"File processing could not start: {redact_text(str(exc))}"[:1000],
                                )
                                for version in versions
                            ],
                        )
                        raise
                    source_records = {item.index: record for item, record in zip(pending_items, records, strict=True)}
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
                    try:
                        if not isinstance(s3_key, str) or not s3_key.strip():
                            raise ValueError("Missing s3_key for KB ingest item")
                        if idx in source_records:
                            result = await run_with_processing_lease(
                                kb.process_file_incrementally(
                                    s3_key=s3_key,
                                    force_reprocess=True,
                                    source_record=source_records[idx],
                                    job_ownership=ownership,
                                ),
                                ownership,
                            )
                        else:
                            result = await kb.add_content(s3_key=s3_key, force_reprocess=True)
                        record = {"index": idx, "success": True, "result": result, "error": None}
                    except BatchJobClaimLost:
                        raise
                    except Exception as e:
                        safe_error = f"File processing failed: {redact_text(str(e))}"[:1000]
                        logger.error(f"KB ingest failed for {s3_key}: {safe_error}", exc_info=True)
                        record = {"index": idx, "success": False, "result": None, "error": safe_error}
                        if idx in source_records:
                            source = source_records[idx]
                            source_failures.append(
                                SourceProcessingFailure(
                                    document_id=source.document_id,
                                    generation=source.generation,
                                    error_message=safe_error,
                                )
                            )
                    page_results.append(record)
                    processed_any = True
                    refreshed = await refresh_processing_lease(ownership)
                    if refreshed is None:
                        logger.info(
                            "Stopping KB ingest job because the processing lease is no longer active",
                            extra={"job_id": job_id, "tenant_id": tenant_id},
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


async def process_kb_index_job(
    *,
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str,
    operation: str,
) -> None:
    """Claim one durable KB index job and delegate it to the knowledge domain service."""
    from framework.knowledge import refresh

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
            job_id=job_id, tenant_id=tenant_id, operation=operation, request_payload=request_payload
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
    "process_async_job",
    "process_goal_check_now_job",
    "process_goal_continuation_follow_up_job",
    "process_goal_start_follow_up_job",
    "process_goal_timer_job",
    "process_goal_turn_review_job",
    "process_artifact_goal_follow_up_job",
    "process_sub_agent_job",
    "process_tool_job",
    "process_kb_ingest_job",
    "process_kb_index_job",
]
