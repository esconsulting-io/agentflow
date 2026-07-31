# pyright: reportArgumentType=false
"""
Batch job processor.

Handles background processing of batch jobs submitted via the API.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
import hashlib
import hmac
import json
from time import monotonic
from typing import Any
import uuid

import aiohttp
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from framework.agents.history_rebuilder import get_sub_agent_scoped_history_cached
from framework.batch.background_follow_up import (
    background_follow_up_call_id,
    background_follow_up_seed_part_id,
    background_result_extra_metadata,
    background_result_output_data,
    build_background_completion_follow_up_payload,
)
from framework.batch.job_store import (
    count_item_statuses,
    get_pending_items,
    get_status,
    is_terminal_async_job_status,
    mark_async_job_terminal_in_session,
    mark_cancelled,
    mark_completed,
    mark_failed,
    mark_processing,
    mark_provider_batch_completed,
    mark_provider_batch_failed,
    mark_provider_batch_submitted,
    refresh_processing_lease,
    retry_processing_job,
    save_results,
    update_provider_batch_metadata,
)
from framework.batch.models import CompletionRequest
from framework.batch.provider_batches import (
    ProviderBatchError,
    cancel_provider_batch,
    poll_provider_batch,
    submit_provider_batch,
)
from framework.batch.wake_throttle import interim_wake_slot
from framework.cancellation import OperationCancelled, deregister_call, register_call
from framework.context.tool_context import (
    build_internal_proxy_principal,
    clear_context,
    current_auth_principal,
    get_user_id,
    set_agent_name,
    set_full_context,
)
from framework.database.connection import get_current_tenant, get_database, validate_tenant_name
from framework.evals.context import optional_fixture_scope
from framework.exceptions import ToolExecutionError
from framework.execution.runtime_context import RuntimeContext
from framework.goals.feature_policy import is_goal_feature_enabled
from framework.knowledge.sources.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    assert_url_fetch_allowed,
)
from framework.llm.model_registry import normalize_supported_model_id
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
)
from framework.observability.metrics import safe_increment
from framework.security.redaction import redact_text, redact_value
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService
from framework.services.executable_approval import (
    approval_terminal_event_from_event,
    handle_executable_approval_workflow,
)
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
    TERMINAL_OUTCOME_USER_STOPPED,
    terminal_outcome_from_metadata,
)
from framework.services.execution_guard import execution_guard
from framework.services.execution_service import ExecutionService
from framework.services.goal_background_run_guard import GoalBackgroundRunInFlightError
from framework.services.goal_progress_jobs import GOAL_PROGRESS_FOLLOW_UP_OPERATION
from framework.services.graphql_client import get_internal_api_token
from framework.services.outbox_handlers import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from framework.services.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply
from framework.services.root_agent_follow_up_service import trigger_agent_follow_up
from framework.tools.auth import validate_tool_execution_policy
from framework.tools.clean_validation import (
    parse_tool_input_to_args,
    validate_pydantic_arguments_preserving_explicit_nulls,
)
from framework.tools.result_serialization import sub_agent_result_for_parent, tool_result_artifact_ids
from framework.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from framework.utils.conversation_stream_notifications import notify_conversation_stream_changed
from framework.utils.kwargs_utils import build_call_id
from framework.utils.validation import require_non_empty_str

logger = get_logger()
BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS = 900.0
ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS = 30.0
BATCH_COMPLETION_CHUNK_SIZE = 100
CHILD_MESSAGE_WAKE_JOB_MAX_ATTEMPTS = 3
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
# jobs whose `processing_lease_at` exceeds 1800s, but that only frees
# the database row — the worker thread is still awaiting the hung
# `execute_operation` call. Bounding the per-chunk wait here unblocks
# the worker so it can pick up other queued jobs while the recovery
# sweep handles the requeue. 1800s aligns with the stale-lease window.
BATCH_CHUNK_TIMEOUT_SECONDS = 1800.0
WEBHOOK_TIMEOUT_SECONDS = 10.0
_WEBHOOK_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_PROVIDER_BATCH_SERVICE_TIER_PROVIDERS = frozenset({"anthropic", "google", "openai", "xai"})
_USD_TICKS_PER_DOLLAR = 10_000_000_000
_COST_COMPONENT_FIELDS = ("input_cost_usd", "output_cost_usd", "cached_cost_usd", "cache_write_cost_usd")


def _batch_usage_cache_tokens(usage: Any) -> tuple[int, int]:
    cache_read = (
        usage_int(usage, "cache_read_input_tokens")
        if usage_field(usage, "cache_read_input_tokens") is not None
        else None
    )
    cache_create = (
        usage_int(usage, "cache_creation_input_tokens")
        if usage_field(usage, "cache_creation_input_tokens") is not None
        else None
    )
    if cache_read is None or cache_create is None:
        details = usage_details(usage, "prompt_tokens_details", "input_tokens_details")
        if details is not None:
            if cache_read is None:
                cache_read = usage_int(details, "cached_tokens")
            if cache_create is None:
                cache_create = usage_int(details, "cache_creation_tokens")
    return cache_read or 0, cache_create or 0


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
    cache_read, cache_create = _batch_usage_cache_tokens(usage)
    return {
        "input_tokens": usage_int(usage, "prompt_tokens", "input_tokens"),
        "output_tokens": usage_int(usage, "completion_tokens", "output_tokens"),
        "cached_tokens": cache_read,
        "cache_write_tokens": cache_create,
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
    return totals if totals["input_tokens"] > 0 or totals["output_tokens"] > 0 else None


def _provider_batch_service_tier(provider: str) -> str | None:
    return "batch" if provider in _PROVIDER_BATCH_SERVICE_TIER_PROVIDERS else None


def _provider_batch_item_model(item: dict[str, Any], fallback_model: str) -> str:
    provider_model = item.get("provider_model")
    return provider_model if isinstance(provider_model, str) and provider_model else fallback_model


def _compute_provider_batch_breakdown(
    *,
    provider: str,
    model: str,
    usage_items: list[dict[str, Any]],
    provider_reported_cost: bool = False,
) -> dict[str, Any] | None:
    from framework.billing.pricing import compute_cost

    breakdowns: list[dict[str, Any]] = []
    provider_models: set[str] = set()
    provider_model_fallbacks: set[str] = set()
    service_tier = _provider_batch_service_tier(provider)
    cost_service_tier = None if provider == "xai" and provider_reported_cost else service_tier
    for item in usage_items:
        usage = item["usage"]
        usage_tokens = _batch_usage_tokens(usage)
        if usage_tokens["input_tokens"] <= 0 and usage_tokens["output_tokens"] <= 0:
            continue
        cost_model = _provider_batch_item_model(item, model)
        provider_models.add(cost_model)
        non_cached_input = max(
            0,
            usage_tokens["input_tokens"] - usage_tokens["cached_tokens"] - usage_tokens["cache_write_tokens"],
        )
        try:
            breakdown = compute_cost(
                model_name=cost_model,
                input_tokens=non_cached_input,
                output_tokens=usage_tokens["output_tokens"],
                cached_tokens=usage_tokens["cached_tokens"],
                cache_write_tokens=usage_tokens["cache_write_tokens"],
                service_tier=cost_service_tier,
            )
        except KeyError:
            if cost_model == model:
                raise
            provider_model_fallbacks.add(cost_model)
            breakdown = compute_cost(
                model_name=model,
                input_tokens=non_cached_input,
                output_tokens=usage_tokens["output_tokens"],
                cached_tokens=usage_tokens["cached_tokens"],
                cache_write_tokens=usage_tokens["cache_write_tokens"],
                service_tier=cost_service_tier,
            )
        basis = breakdown["pricing_basis"]
        if isinstance(basis, dict):
            if service_tier is not None:
                basis["service_tier"] = service_tier
            basis["provider_model"] = cost_model
            if cost_model != model:
                basis["requested_model"] = model
            if cost_model in provider_model_fallbacks:
                basis["provider_model_pricing_fallback"] = model
        breakdowns.append(breakdown)

    if not breakdowns:
        return None

    cost_fields = ("input_cost_usd", "output_cost_usd", "cached_cost_usd", "cache_write_cost_usd", "total_cost_usd")
    totals = {field: sum(float(breakdown[field]) for breakdown in breakdowns) for field in cost_fields}
    pricing_versions = sorted({str(breakdown["pricing_version"]) for breakdown in breakdowns})
    pricing_bases = [basis for breakdown in breakdowns if isinstance((basis := breakdown.get("pricing_basis")), dict)]
    first_basis = dict(pricing_bases[0]) if pricing_bases else {}
    rate_tiers = sorted({str(basis.get("rate_tier")) for basis in pricing_bases if basis.get("rate_tier")})
    service_tier_pricing = sorted(
        {str(basis.get("service_tier_pricing")) for basis in pricing_bases if basis.get("service_tier_pricing")}
    )
    first_basis.update(
        {
            "batch_cost_computation": "per_item" if len(usage_items) > 1 else "single_item",
            "batch_priced_item_count": len(breakdowns),
            "batch_provider_models": sorted(provider_models),
            "batch_provider_model_pricing_fallbacks": sorted(provider_model_fallbacks),
            "batch_rate_tiers": rate_tiers,
            "batch_service_tier_pricing": service_tier_pricing,
            "pricing_versions": pricing_versions,
            "rate_tier": rate_tiers[0] if len(rate_tiers) == 1 else "mixed",
            "service_tier_pricing": service_tier_pricing[0] if len(service_tier_pricing) == 1 else "mixed",
        }
    )

    return {
        **totals,
        "pricing_version": pricing_versions[0] if len(pricing_versions) == 1 else "mixed",
        "pricing_basis": first_basis,
    }


def _usd_from_ticks(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0:
        return float(value) / _USD_TICKS_PER_DOLLAR
    return None


def _provider_reported_batch_cost_usd(
    provider: str,
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
) -> tuple[float, str] | None:
    if provider != "xai":
        return None

    item_costs: list[float] = []
    for result in item_results:
        usage = result.get("usage") if isinstance(result, dict) else None
        if not isinstance(usage, dict):
            continue
        cost = _usd_from_ticks(usage.get("cost_in_usd_ticks"))
        if cost is not None:
            item_costs.append(cost)
    if item_costs:
        return sum(item_costs), "usage.cost_in_usd_ticks"

    cost_breakdown = provider_metadata.get("cost_breakdown")
    if isinstance(cost_breakdown, dict):
        for key in ("total_cost_usd_ticks", "total_cost_ticks"):
            cost = _usd_from_ticks(cost_breakdown.get(key))
            if cost is not None:
                return cost, f"cost_breakdown.{key}"
    return None


def _apply_provider_reported_total_cost(breakdown: dict[str, Any], total_cost_usd: float, source: str) -> None:
    estimated_total = sum(float(breakdown[field]) for field in _COST_COMPONENT_FIELDS)
    if estimated_total > 0:
        multiplier = total_cost_usd / estimated_total
        for field in _COST_COMPONENT_FIELDS:
            breakdown[field] = float(breakdown[field]) * multiplier
    else:
        for field in _COST_COMPONENT_FIELDS:
            breakdown[field] = 0.0
        breakdown["output_cost_usd"] = total_cost_usd

    breakdown["total_cost_usd"] = total_cost_usd
    pricing_basis = breakdown["pricing_basis"]
    if isinstance(pricing_basis, dict):
        pricing_basis.update(
            {
                "service_tier_pricing": "provider_reported",
                "provider_reported_cost": True,
                "provider_reported_cost_source": source,
                "provider_reported_total_cost_usd": total_cost_usd,
                "estimated_component_allocation": True,
            }
        )


def _provider_reported_cost_only_breakdown(
    *,
    provider: str,
    model: str,
    total_cost_usd: float,
    source: str,
) -> dict[str, Any]:
    from framework.billing.pricing import get_pricing_version

    return {
        "input_cost_usd": 0.0,
        "output_cost_usd": total_cost_usd,
        "cached_cost_usd": 0.0,
        "cache_write_cost_usd": 0.0,
        "total_cost_usd": total_cost_usd,
        "pricing_version": get_pricing_version(),
        "pricing_basis": {
            "model_name": model,
            "provider": provider,
            "rate_tier": "unknown",
            "service_tier": _provider_batch_service_tier(provider) or "default",
            "service_tier_pricing": "provider_reported",
            "provider_reported_cost": True,
            "provider_reported_cost_source": source,
            "provider_reported_total_cost_usd": total_cost_usd,
            "estimated_component_allocation": False,
            "batch_cost_computation": "provider_reported_cost_only",
        },
    }


async def _record_provider_batch_usage_event(
    *,
    job_id: str,
    request: CompletionRequest,
    tenant_id: str | None,
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
) -> None:
    if not tenant_id:
        return None
    provider = str(provider_metadata.get("provider") or "").lower()
    model = str(provider_metadata.get("model") or request.model or "")
    if not model:
        raise ProviderBatchError(f"Provider batch {job_id} completed without a billable model")

    from framework.llm.litellm_service import record_llm_usage_event

    provider_cost = _provider_reported_batch_cost_usd(provider, provider_metadata, item_results)
    usage_items, usage_source = _provider_batch_usage_items(provider_metadata, item_results)
    usage_totals = _provider_batch_usage_totals(usage_items)
    used_provider_cost_only = False
    if usage_totals is None:
        if provider_cost is not None:
            provider_total_cost_usd, provider_cost_source = provider_cost
            breakdown = _provider_reported_cost_only_breakdown(
                provider=provider,
                model=model,
                total_cost_usd=provider_total_cost_usd,
                source=provider_cost_source,
            )
            used_provider_cost_only = True
            usage_totals = {
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "cache_write_tokens": 0,
                "reasoning_tokens": 0,
            }
        else:
            raise ProviderBatchError(f"Provider batch {job_id} completed without billable usage details")
    else:
        try:
            breakdown = _compute_provider_batch_breakdown(
                provider=provider,
                model=model,
                usage_items=usage_items,
                provider_reported_cost=provider_cost is not None,
            )
        except KeyError as exc:
            raise ProviderBatchError(f"Provider batch {job_id} has no pricing for model {model!r}") from exc
        if breakdown is None:
            raise ProviderBatchError(f"Provider batch {job_id} completed without billable usage details")

    if provider == "xai" and provider_cost is None:
        raise ProviderBatchError(f"xAI provider batch {job_id} completed without provider-reported cost")
    if provider_cost is not None and not used_provider_cost_only:
        provider_total_cost_usd, provider_cost_source = provider_cost
        _apply_provider_reported_total_cost(breakdown, provider_total_cost_usd, provider_cost_source)

    owner_user_id: str | None = None
    with contextlib.suppress(Exception):
        job = await get_status(job_id)
        raw_owner = job.get("created_by_user_id") if job else None
        owner_user_id = raw_owner if isinstance(raw_owner, str) and raw_owner else None

    usage_principal = (
        build_internal_proxy_principal(tenant_id=tenant_id, user_id=owner_user_id) if owner_user_id else None
    )
    principal_token = current_auth_principal.set(usage_principal)
    try:
        usage_recorded = await record_llm_usage_event(
            tenant_id=tenant_id,
            context=None,
            model=model,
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
            usage_event_key=f"provider_batch_usage_{job_id}",
            success=True,
            metadata={
                "operation": "provider_batch",
                "batch_job_id": job_id,
                "provider_batch_id": provider_metadata.get("provider_batch_id"),
                "provider_batch_status": provider_metadata.get("provider_status"),
                "request_counts": provider_metadata.get("request_counts"),
                "item_count": provider_metadata.get("item_count"),
                "usage_source": usage_source,
            },
        )
        if not usage_recorded:
            raise ProviderBatchError(f"Provider batch {job_id} usage row could not be enqueued")
        return None
    finally:
        current_auth_principal.reset(principal_token)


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
    job_id: str,
    request: CompletionRequest,
    tenant_id: str | None,
) -> bool:
    """Complete a recovered job whose item rows are already terminal."""
    status_counts = await count_item_statuses(job_id)
    if not status_counts:
        error = "Batch job has no item checkpoints to process"
        failed = await mark_failed(job_id, error)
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
        failed = await mark_failed(job_id, error)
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

    completed = await mark_completed(job_id)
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
    payload = dict(request_payload)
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
    started = await mark_processing(job_id)
    if not started:
        logger.info(
            "Skipping batch job processing because job is not queued",
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
        return
    batch_call_id = f"batch_{job_id}"
    cancellation_token = await register_call(batch_call_id, tenant=tenant_id, user_id=user_id)
    webhook_request: CompletionRequest | None = None
    heartbeat_stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(
        _heartbeat_processing_lease(job_id=job_id, role="batch", stop_event=heartbeat_stop),
        name=f"batch_completion_heartbeat_{job_id}",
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
                        job_id=job_id,
                        request=request_for_config,
                        tenant_id=tenant_id,
                    )
                    return
                break

            if cancellation_token.is_set():
                raise OperationCancelled("batch")
            payload = dict(request_payload)
            payload["items"] = [item.data for item in pending_items]
            request = CompletionRequest.model_validate(payload)
            webhook_request = request
            config = request.to_config()
            item_chunk = [
                (pending_item.index, config_item)
                for pending_item, config_item in zip(pending_items, config.items, strict=True)
            ]
            results = await asyncio.wait_for(
                execute_operation(
                    config,
                    tenant_id=tenant_id,
                    max_concurrent=max_concurrent,
                    cancellation_token=cancellation_token,
                    usage_event_keys=[f"batch_usage_{job_id}_{pending_item.index}" for pending_item in pending_items],
                ),
                timeout=BATCH_CHUNK_TIMEOUT_SECONDS,
            )
            chunk_formatted = _format_checkpoint_results(job_id=job_id, item_chunk=item_chunk, results=results)
            total_items += len(chunk_formatted)
            successful_items += sum(1 for record in chunk_formatted if record["success"])
            await save_results(job_id, chunk_formatted)
            if not await refresh_processing_lease(job_id):
                logger.info(
                    "Stopping batch job because the processing lease is no longer active",
                    extra={"job_id": job_id, "tenant_id": tenant_id},
                )
                return

        completed = await mark_completed(job_id)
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
    except asyncio.TimeoutError:
        # `str(asyncio.TimeoutError())` is the empty string, so falling through
        # to the broad handler below would persist a blank `error` column —
        # operators couldn't tell a hung chunk from any other failure.
        timeout_message = f"Batch chunk timed out after {BATCH_CHUNK_TIMEOUT_SECONDS}s"
        logger.error(
            timeout_message,
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
        await mark_failed(job_id, timeout_message)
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
        await mark_failed(job_id, str(exc))
        with contextlib.suppress(Exception):
            request = _completion_request_with_fallback_item(webhook_request, request_payload)
            await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await deregister_call(batch_call_id)


async def process_provider_batch_submission(
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str | None,
) -> None:
    """Submit a queued completion job to a provider Batch API and release local ownership."""
    started = await mark_processing(job_id)
    if not started:
        logger.info(
            "Skipping provider batch submission because job is not queued",
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
        return
    pending_items = await get_pending_items(job_id)
    if not pending_items:
        await mark_failed(job_id, "Provider batch has no pending items to submit")
        return
    payload = dict(request_payload)
    payload["items"] = [item.data for item in pending_items]
    request = _completion_request_with_fallback_item(None, payload)
    try:
        submission = await submit_provider_batch(job_id=job_id, request=request, tenant_id=tenant_id)
        submitted = await mark_provider_batch_submitted(job_id, submission.provider_metadata)
        if not submitted:
            current = await get_status(job_id)
            current_status = current.get("status") if current else None
            if current_status == "cancelled":
                with contextlib.suppress(Exception):
                    await cancel_provider_batch(
                        provider_metadata=submission.provider_metadata,
                        tenant_id=tenant_id,
                    )
            logger.warning(
                "Provider batch was accepted but job did not move to submitted",
                extra={"job_id": job_id, "tenant_id": tenant_id, "current_status": current_status},
            )
            return
        logger.info(
            "Submitted provider batch job",
            extra={
                "job_id": job_id,
                "tenant_id": tenant_id,
                "provider": submission.provider_metadata.get("provider"),
                "provider_batch_id": submission.provider_metadata.get("provider_batch_id"),
            },
        )
    except Exception as exc:
        logger.error(
            f"Provider batch submission failed for job {job_id}: {exc}",
            exc_info=True,
            extra={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        await mark_failed(job_id, str(exc))
        with contextlib.suppress(Exception):
            await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)


async def poll_submitted_provider_batch_job(
    job_id: str,
    request_payload: dict[str, Any],
    metadata: dict[str, Any],
    tenant_id: str | None,
) -> None:
    """Poll a provider-owned batch job and hydrate item results when terminal."""
    provider_metadata = metadata.get("provider_batch") if isinstance(metadata.get("provider_batch"), dict) else {}
    if not provider_metadata:
        await mark_provider_batch_failed(job_id, "Provider batch metadata is missing")
        return

    request: CompletionRequest | None = None
    try:
        request = _completion_request_with_fallback_item(None, request_payload)
        poll_result = await poll_provider_batch(
            request=request,
            provider_metadata=provider_metadata,
            tenant_id=tenant_id,
        )
        if poll_result.provider_metadata:
            await update_provider_batch_metadata(job_id, poll_result.provider_metadata)
        if not poll_result.is_terminal:
            return

        terminal_status = poll_result.terminal_status or "failed"
        if terminal_status == "completed":
            merged_metadata = {**provider_metadata, **poll_result.provider_metadata}
            expected_count = _provider_batch_item_count(merged_metadata)
            _validate_provider_item_results(job_id, poll_result.item_results, expected_count)
            await _record_provider_batch_usage_event(
                job_id=job_id,
                request=request,
                tenant_id=tenant_id,
                provider_metadata=merged_metadata,
                item_results=poll_result.item_results,
            )
            if poll_result.item_results:
                await save_results(job_id, poll_result.item_results)
            completed = await mark_provider_batch_completed(job_id)
            if completed:
                await _deliver_batch_webhook(job_id=job_id, request=request, status="completed", tenant_id=tenant_id)
            return
        if poll_result.item_results:
            await save_results(job_id, poll_result.item_results)
        if terminal_status == "cancelled":
            cancelled = await mark_cancelled(job_id, poll_result.error or "Provider batch was cancelled")
            if cancelled:
                await _deliver_batch_webhook(job_id=job_id, request=request, status="cancelled", tenant_id=tenant_id)
            return

        error = poll_result.error or "Provider batch failed"
        failed = await mark_provider_batch_failed(job_id, error)
        if failed:
            await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
    except ProviderBatchError as exc:
        logger.error(
            f"Provider batch polling failed for job {job_id}: {exc}",
            exc_info=True,
            extra={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        failed = await mark_provider_batch_failed(job_id, str(exc))
        if failed and request is not None:
            await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)
    except Exception as exc:
        logger.error(
            f"Provider batch polling failed unexpectedly for job {job_id}: {exc}",
            exc_info=True,
            extra={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        failed = await mark_provider_batch_failed(job_id, str(exc))
        if failed and request is not None:
            await _deliver_batch_webhook(job_id=job_id, request=request, status="failed", tenant_id=tenant_id)


def _provider_batch_item_count(provider_metadata: dict[str, Any]) -> int | None:
    raw_count = provider_metadata.get("item_count")
    if raw_count is None:
        return None
    try:
        count = int(raw_count)
    except (TypeError, ValueError):
        return None
    return count if count >= 0 else None


def _validate_provider_item_results(
    job_id: str,
    item_results: list[dict[str, Any]],
    expected_count: int | None,
) -> None:
    seen_indexes: set[int] = set()
    for result in item_results:
        index = result.get("index")
        if not isinstance(index, int) or index < 0:
            raise ProviderBatchError(f"Provider batch {job_id} returned invalid item index {index!r}")
        if expected_count is not None and index >= expected_count:
            raise ProviderBatchError(
                f"Provider batch {job_id} returned item index {index} outside expected range 0-{expected_count - 1}"
            )
        if index in seen_indexes:
            raise ProviderBatchError(f"Provider batch {job_id} returned duplicate item index {index}")
        seen_indexes.add(index)

    if expected_count is None or len(seen_indexes) == expected_count:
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
    if operation in {
        "child_message_wake",
        "goal_continuation_follow_up",
        GOAL_PROGRESS_FOLLOW_UP_OPERATION,
        "goal_start_follow_up",
        "goal_checkpoint_after_run",
        "goal_system_recheck",
    }:
        _require_async_job_internal_auth_marker(request_payload)
    else:
        _require_async_job_internal_auth(request_payload)
    conversation_id = request_payload.get("conversation_id")
    agent_id = request_payload.get("agent_id")
    resolved_agent_id: str | None = None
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
    set_full_context(
        bearer_token=None,
        tenant_id=resolved_tenant_id,
        user_id=resolved_user_id,
        agent_id=resolved_agent_id,
        auth_principal=build_internal_proxy_principal(
            tenant_id=resolved_tenant_id,
            user_id=resolved_user_id,
        ),
    )
    try:
        if operation == "child_message_wake":
            wants_reply = request_payload.get("wants_reply")
            if type(wants_reply) is not bool:
                raise ValueError("wants_reply must be a bool")
            seq = request_payload.get("seq")
            if type(seq) is not int or seq < 0:
                raise ValueError("seq must be a non-negative integer")
            await process_child_message_wake_job(
                job_id=job_id,
                child_job_id=require_non_empty_str(request_payload.get("child_job_id"), "child_job_id"),
                conversation_id=require_non_empty_str(request_payload.get("conversation_id"), "conversation_id"),
                sub_agent_name=require_non_empty_str(request_payload.get("sub_agent_name"), "sub_agent_name"),
                child_call_id=require_non_empty_str(request_payload.get("child_call_id"), "child_call_id"),
                message=require_non_empty_str(request_payload.get("message"), "message"),
                wants_reply=wants_reply,
                seq=seq,
            )
            return
        if operation == "goal_continuation_follow_up":
            await process_goal_continuation_follow_up_job(
                job_id=job_id,
                continuation_id=require_non_empty_str(request_payload.get("continuation_id"), "continuation_id"),
                idempotency_key=require_non_empty_str(request_payload.get("idempotency_key"), "idempotency_key"),
                user_id=resolved_user_id,
            )
            return
        if operation == GOAL_PROGRESS_FOLLOW_UP_OPERATION:
            goal_version = request_payload.get("goal_version")
            if isinstance(goal_version, bool) or not isinstance(goal_version, int) or goal_version <= 0:
                raise ValueError("goal_version must be a positive integer")
            eval_fixture_set = request_payload.get("eval_fixture_set")
            if eval_fixture_set is not None:
                eval_fixture_set = require_non_empty_str(eval_fixture_set, "eval_fixture_set")
            await process_goal_progress_follow_up_job(
                job_id=job_id,
                goal_id=require_non_empty_str(request_payload.get("goal_id"), "goal_id"),
                goal_version=goal_version,
                reason_key=require_non_empty_str(request_payload.get("reason_key"), "reason_key"),
                user_id=resolved_user_id,
                eval_fixture_set=eval_fixture_set,
            )
            return
        if operation == "goal_start_follow_up":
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
        if operation == "goal_system_recheck":
            await process_goal_system_recheck_job(
                job_id=job_id,
                continuation_id=require_non_empty_str(request_payload.get("continuation_id"), "continuation_id"),
                idempotency_key=require_non_empty_str(request_payload.get("idempotency_key"), "idempotency_key"),
                feature_enabled=is_goal_feature_enabled(resolved_tenant_id),
            )
            return
        if operation == "goal_checkpoint_after_run":
            expected_goal_version = request_payload.get("expected_goal_version")
            if isinstance(expected_goal_version, bool) or not isinstance(expected_goal_version, int):
                raise ValueError("expected_goal_version must be a positive integer")
            if expected_goal_version <= 0:
                raise ValueError("expected_goal_version must be a positive integer")
            await process_goal_checkpoint_after_run_job(
                job_id=job_id,
                conversation_id=require_non_empty_str(request_payload.get("conversation_id"), "conversation_id"),
                root_call_id=require_non_empty_str(request_payload.get("root_call_id"), "root_call_id"),
                goal_id=require_non_empty_str(request_payload.get("goal_id"), "goal_id"),
                expected_goal_version=expected_goal_version,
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
                model=request_payload.get("model"),
                temperature=request_payload.get("temperature"),
                max_tokens=request_payload.get("max_tokens"),
                top_p=request_payload.get("top_p"),
                frequency_penalty=request_payload.get("frequency_penalty"),
                presence_penalty=request_payload.get("presence_penalty"),
                reasoning_effort=request_payload.get("reasoning_effort"),
                voice=request_payload.get("voice"),
                style=request_payload.get("style"),
                verbosity=request_payload.get("verbosity"),
                skip_initial_pending_injection_check=_optional_bool_from_payload(
                    request_payload.get("skip_initial_pending_injection_check"),
                    "skip_initial_pending_injection_check",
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
                **sub_agent_guard_kwargs,
            )
            return

        if operation == "tool_async":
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
                timeout_seconds=timeout_seconds,
                **tool_guard_kwargs,
            )
            return

        raise ValueError(f"Unsupported async operation '{operation}'")
    finally:
        clear_context()


async def process_goal_continuation_follow_up_job(
    *,
    job_id: str,
    continuation_id: str,
    idempotency_key: str,
    user_id: str,
) -> None:
    """Run a persisted goal continuation follow-up from the async worker."""
    try:
        started = await mark_processing(job_id)
    except (TypeError, ValueError, RuntimeError):
        logger.warning(f"mark_processing raised for goal continuation job {job_id}; cleaning up", exc_info=True)
        return
    if not started:
        logger.info(
            "Skipping goal continuation follow-up job because job is not queued",
            extra={"job_id": job_id, "continuation_id": continuation_id},
        )
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(
        _heartbeat_processing_lease(job_id=job_id, role="goal-continuation", stop_event=heartbeat_stop),
        name=f"goal_continuation_heartbeat_{job_id}",
    )
    try:
        from framework.services.goal_continuation_runner import run_goal_continuation_follow_up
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
        handled_snapshot = await run_goal_continuation_follow_up(record)
        result = {
            "status": "completed",
            "continuation_id": continuation_id,
            "goal_id": record.snapshot.goal.id,
            "goal_status": (
                handled_snapshot.goal.status if handled_snapshot is not None else record.snapshot.goal.status
            ),
        }
        await save_results(job_id, _single_result(True, result))
        await mark_completed(job_id)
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
        if await _retry_goal_background_run_conflict(job_id, exc):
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
        from framework.services.goal_continuation_runner import record_goal_continuation_busy_failure

        busy_snapshot = await record_goal_continuation_busy_failure(record)
        if busy_snapshot is None:
            raise RuntimeError("Goal continuation busy checkpoint was not recorded") from exc
        with contextlib.suppress(Exception):
            await save_results(
                job_id,
                _single_result(
                    False,
                    {
                        "error_message": str(exc),
                        "error_type": type(exc).__name__,
                        "continuation_id": continuation_id,
                    },
                ),
            )
        await mark_failed(job_id, str(exc))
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
            await save_results(job_id, _single_result(False, error))
        await mark_failed(job_id, str(exc))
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
    eval_fixture_set: str | None = None,
) -> None:
    """Run a persisted goal progress reassessment from the async worker."""
    try:
        started = await mark_processing(job_id)
    except (TypeError, ValueError, RuntimeError):
        logger.warning(
            "Mark processing raised for goal progress job",
            event="goal_progress_follow_up_mark_processing_failed",
            data={"job_id": job_id},
            exc_info=True,
        )
        return
    if not started:
        logger.info(
            "Skipping goal progress follow-up job because job is not queued",
            event="goal_progress_follow_up_job_skipped",
            data={"job_id": job_id, "reason": "job_not_queued"},
        )
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(
        _heartbeat_processing_lease(job_id=job_id, role="goal-progress", stop_event=heartbeat_stop),
        name=f"goal_progress_heartbeat_{job_id}",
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

        with optional_fixture_scope(eval_fixture_set):
            handled_snapshot = await run_goal_progress_follow_up(
                snapshot,
                reason_key=reason_key,
                run_user_id=user_id,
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
        await save_results(job_id, _single_result(True, result))
        await mark_completed(job_id)
    except GoalBackgroundRunInFlightError as exc:
        if await _retry_goal_background_run_conflict(job_id, exc):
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
                job_id,
                _single_result(
                    False,
                    {"error_message": str(exc), "error_type": type(exc).__name__, "goal_id": goal_id},
                ),
            )
        await mark_failed(job_id, str(exc))
    except Exception as exc:  # noqa: BLE001 - worker must persist terminal state for retry/visibility.
        logger.error(
            "Goal progress follow-up job failed",
            event="goal_progress_follow_up_job_failed",
            data={"job_id": job_id, "goal_id": goal_id, "reason_key": reason_key, "error_type": type(exc).__name__},
            exc_info=True,
        )
        with contextlib.suppress(Exception):
            await save_results(
                job_id,
                _single_result(
                    False,
                    {"error_message": str(exc), "error_type": type(exc).__name__, "goal_id": goal_id},
                ),
            )
        await mark_failed(job_id, str(exc))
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
        started = await mark_processing(job_id)
    except (TypeError, ValueError, RuntimeError):
        logger.warning(f"mark_processing raised for goal start job {job_id}; cleaning up", exc_info=True)
        return
    if not started:
        logger.info("Skipping goal start follow-up job because job is not queued", extra={"job_id": job_id})
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(
        _heartbeat_processing_lease(job_id=job_id, role="goal-start", stop_event=heartbeat_stop),
        name=f"goal_start_heartbeat_{job_id}",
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
        await save_results(job_id, _single_result(True, result))
        await mark_completed(job_id)
    except GoalBackgroundRunInFlightError as exc:
        if await _retry_goal_background_run_conflict(job_id, exc):
            return
        from framework.services.goal_start_follow_up import record_goal_start_busy_failure

        busy_snapshot = await record_goal_start_busy_failure(snapshot)
        if busy_snapshot is None:
            raise RuntimeError("Goal start busy checkpoint was not recorded") from exc
        from framework.services.agent_chat_runtime import finish_conversation_run_best_effort

        await finish_conversation_run_best_effort(
            run_id=conversation_run_id,
            status="failed",
            error_info={"error_type": type(exc).__name__, "error_message": str(exc)},
        )
        with contextlib.suppress(Exception):
            await save_results(
                job_id,
                _single_result(
                    False,
                    {"error_message": str(exc), "error_type": type(exc).__name__, "goal_id": goal_id},
                ),
            )
        await mark_failed(job_id, str(exc))
    except Exception as exc:  # noqa: BLE001 - worker must persist terminal state for retry/visibility.
        logger.error(
            "Goal start follow-up job failed",
            event="goal_start_follow_up_job_failed",
            data={"job_id": job_id, "goal_id": goal_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        with contextlib.suppress(Exception):
            await save_results(
                job_id,
                _single_result(
                    False,
                    {"error_message": str(exc), "error_type": type(exc).__name__, "goal_id": goal_id},
                ),
            )
        await mark_failed(job_id, str(exc))
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


async def process_goal_system_recheck_job(
    *,
    job_id: str,
    continuation_id: str,
    idempotency_key: str,
    feature_enabled: bool,
) -> None:
    """Convert a due system recheck into the standard continuation follow-up."""
    if not await mark_processing(job_id):
        return
    try:
        from framework.goals.models import GoalContinuationRequest
        from framework.services.goal_service import GoalService
        from framework.services.goal_turn_contract import SYSTEM_RECHECK_SUMMARY

        await GoalService.record_continuation_request_and_enqueue_follow_up(
            continuation_id,
            GoalContinuationRequest(
                actor_type="system",
                actor_id="turn_contract",
                summary=SYSTEM_RECHECK_SUMMARY,
                idempotency_key=idempotency_key,
                metadata={"system_recheck": True},
            ),
            feature_enabled=feature_enabled,
        )
        await save_results(
            job_id,
            _single_result(True, {"status": "completed", "continuation_id": continuation_id}),
        )
        await mark_completed(job_id)
    except Exception as exc:  # noqa: BLE001 - delayed wake jobs must persist retry or terminal failure.
        from config.settings import GOAL_CHECKPOINT_JOB_MAX_ATTEMPTS

        if await retry_processing_job(
            job_id,
            str(exc),
            max_attempts=GOAL_CHECKPOINT_JOB_MAX_ATTEMPTS,
            retry_backoff_seconds=30,
        ):
            logger.warning(
                "Goal system recheck job failed and was requeued",
                event="goal_system_recheck_job_requeued",
                data={
                    "job_id": job_id,
                    "continuation_id": continuation_id,
                    "error_type": type(exc).__name__,
                },
                exc_info=True,
            )
            return
        with contextlib.suppress(Exception):
            await save_results(
                job_id,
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
            "Goal system recheck job failed",
            event="goal_system_recheck_job_failed",
            data={
                "job_id": job_id,
                "continuation_id": continuation_id,
                "error_type": type(exc).__name__,
            },
            exc_info=True,
        )
        await mark_failed(job_id, str(exc))


async def process_goal_checkpoint_after_run_job(
    *,
    job_id: str,
    conversation_id: str,
    root_call_id: str,
    goal_id: str,
    expected_goal_version: int,
) -> None:
    """Run a persisted post-turn goal checkpoint."""
    try:
        started = await mark_processing(job_id)
    except (TypeError, ValueError, RuntimeError):
        logger.warning(f"mark_processing raised for goal checkpoint job {job_id}; cleaning up", exc_info=True)
        return
    if not started:
        logger.info("Skipping goal checkpoint job because job is not queued", extra={"job_id": job_id})
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(
        _heartbeat_processing_lease(job_id=job_id, role="goal-checkpoint", stop_event=heartbeat_stop),
        name=f"goal_checkpoint_heartbeat_{job_id}",
    )
    try:
        from framework.services.goal_checkpoint_controller import checkpoint_active_goal_after_completed_run_result

        result = await checkpoint_active_goal_after_completed_run_result(
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            goal_id=goal_id,
            expected_goal_version=expected_goal_version,
        )
        await save_results(
            job_id,
            _single_result(
                True,
                {
                    "status": "completed",
                    "goal_id": goal_id,
                    "checkpoint_outcome": result.outcome,
                    "goal_status": result.snapshot.goal.status if result.snapshot is not None else None,
                },
            ),
        )
        await mark_completed(job_id)
    except Exception as exc:  # noqa: BLE001 - worker must persist terminal state for retry/visibility.
        from config.settings import GOAL_CHECKPOINT_JOB_MAX_ATTEMPTS

        if await retry_processing_job(job_id, str(exc), max_attempts=GOAL_CHECKPOINT_JOB_MAX_ATTEMPTS):
            logger.warning(
                "Goal checkpoint job failed and was requeued",
                event="goal_checkpoint_after_run_job_requeued",
                data={"job_id": job_id, "goal_id": goal_id, "error_type": type(exc).__name__},
                exc_info=True,
            )
            return
        with contextlib.suppress(Exception):
            from framework.goals.models import GOAL_ACTIVE_STATUSES, GoalCheckpoint
            from framework.services.goal_service import GoalService

            snapshot = await GoalService.get_goal(goal_id)
            if snapshot is not None and snapshot.goal.status in GOAL_ACTIVE_STATUSES:
                await GoalService.record_checkpoint(
                    goal_id,
                    GoalCheckpoint(
                        expected_version=snapshot.goal.version,
                        outcome="block",
                        actor_type="system",
                        actor_id="goal_checkpoint_after_run",
                        summary="Goal checkpoint failed.",
                        status_message=(
                            "I could not update this goal automatically. Review the latest conversation and continue."
                        ),
                        idempotency_key=f"goal_checkpoint_after_run_failure:{job_id}:{snapshot.goal.version}",
                        metadata={"error_type": type(exc).__name__, "root_call_id": root_call_id},
                    ),
                )
        logger.error(
            "Goal checkpoint job failed",
            event="goal_checkpoint_after_run_job_failed",
            data={"job_id": job_id, "goal_id": goal_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        with contextlib.suppress(Exception):
            await save_results(
                job_id,
                _single_result(
                    False,
                    {"error_message": str(exc), "error_type": type(exc).__name__, "goal_id": goal_id},
                ),
            )
        await mark_failed(job_id, str(exc))
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


def _validate_goal_continuation_job_owner(record: Any, user_id: str) -> None:
    goal_owner_user_id = record.snapshot.goal.created_by_user_id
    if goal_owner_user_id is not None and goal_owner_user_id != user_id:
        raise ValueError("Goal continuation follow-up job user does not match the goal owner")


async def _retry_goal_background_run_conflict(job_id: str, error: GoalBackgroundRunInFlightError) -> bool:
    from config.settings import GOAL_BACKGROUND_RUN_CONFLICT_MAX_ATTEMPTS

    return await retry_processing_job(
        job_id,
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
    """Run a persisted artifact-triggered goal continuation from worker state."""
    from framework.artifacts.follow_up import (
        ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
        ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY,
        GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
        trigger_artifact_action_follow_up,
        trigger_goal_progress_after_artifact_action,
    )

    started = await mark_processing(job_id)
    if not started:
        logger.info(
            "Skipping artifact goal follow-up job because it is not queued",
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(
        _heartbeat_processing_lease(job_id=job_id, role="artifact_goal", stop_event=heartbeat_stop),
        name=f"artifact_goal_heartbeat_{job_id}",
    )
    try:
        resolved_tenant_id = require_non_empty_str(tenant_id, "tenant_id")
        resolved_user_id = require_non_empty_str(user_id, "user_id")
        set_full_context(
            bearer_token=None,
            tenant_id=resolved_tenant_id,
            user_id=resolved_user_id,
            auth_principal=build_internal_proxy_principal(
                tenant_id=resolved_tenant_id,
                user_id=resolved_user_id,
            ),
        )
        operation = require_non_empty_str(request_payload.get("operation"), "operation")
        if operation == ARTIFACT_ACTION_FOLLOW_UP_OPERATION:
            summary = request_payload.get("summary")
            if not isinstance(summary, dict):
                raise ValueError("summary must be a JSON object")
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
            )
        elif operation == GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION:
            await trigger_goal_progress_after_artifact_action(
                conversation_id=require_non_empty_str(request_payload.get("conversation_id"), "conversation_id"),
                artifact_action_part_id=require_non_empty_str(
                    request_payload.get(ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY), ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY
                ),
            )
        else:
            raise ValueError(f"Unsupported artifact goal operation {operation!r}")

        completed = await mark_completed(job_id)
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
        if await _retry_goal_background_run_conflict(job_id, exc):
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
        await mark_failed(job_id, str(exc))
    except Exception as exc:
        logger.error(
            "Artifact goal follow-up job failed",
            exc_info=True,
            extra={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
        )
        await mark_failed(job_id, str(exc))
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        clear_context()


def _is_cancelled_result(result: Any) -> bool:
    return isinstance(result, dict) and (
        result.get("cancelled") is True
        or result.get("terminal_outcome") == TERMINAL_OUTCOME_USER_STOPPED
        or result.get("error_type") == "OperationCancelled"
    )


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


async def _trigger_agent_background_follow_up(
    *,
    job_id: str,
    conversation_id: str,
    role: str,
    tool_name: str,
    tool_call_id: str,
    success: bool,
    result: Any,
    trigger_type: str = "background_follow_up",
    trigger_display: str = "Background task completed",
    follow_up_prompt: str | None = None,
) -> None:
    """
    Trigger a root-level agent turn when a background task finishes.

    The completion payload is already persisted on the tool/sub-agent execution part.
    This follow-up asks the main agent to produce the user-facing update, avoiding
    direct raw-output injection into the timeline.

    Callers may supply follow_up_prompt to override the default template (e.g. sleep
    wake-ups use a different prompt structure than tool/sub-agent completions).
    """
    if follow_up_prompt is None:
        status = "cancelled" if _is_cancelled_result(result) else ("completed" if success else "failed")
        follow_up_prompt = (
            f"A non-blocking {role} call you initiated has finished.\n"
            f"- name: {tool_name}\n"
            f"- call_id: {tool_call_id}\n"
            f"- task_id: {job_id}\n"
            f"- status: {status}\n\n"
            "The tool/sub-agent output is already in conversation history. "
            "Respond to the user with a concise update. "
            "If the delegated work was one step of a larger request, continue it now "
            "(dispatch the next tool/sub-agent or produce the deliverable). "
            "Do not re-run work that already succeeded. "
            "Do not dump raw JSON."
        )

    goal_context = None
    try:
        from framework.services.goal_follow_up_context import load_goal_follow_up_context

        goal_context = await load_goal_follow_up_context(conversation_id=conversation_id)
    except Exception as exc:  # noqa: BLE001 - background follow-up should still report the async result.
        logger.warning(
            "Failed to load active goal context for background follow-up",
            data={"job_id": job_id, "conversation_id": conversation_id, "error_type": type(exc).__name__},
            exc_info=True,
        )

    run_kwargs: dict[str, Any] = {
        "enable_reflection": False,
    }
    if goal_context is not None:
        run_kwargs["request_context"] = goal_context.request_context

    follow_up = await trigger_agent_follow_up(
        conversation_id=conversation_id,
        prompt=follow_up_prompt,
        seed_part_id=background_follow_up_seed_part_id(job_id),
        trigger_type=trigger_type,
        trigger_display=trigger_display,
        call_id_prefix="agent_bg_follow_up",
        root_call_id=background_follow_up_call_id(job_id),
        run_on_duplicate_seed=False,
        run_on_incomplete_duplicate_seed=True,
        run_kwargs=run_kwargs,
    )
    if follow_up.failed:
        error_payload = follow_up.error or {}
        error_message = (
            str(error_payload.get("error_message"))
            if isinstance(error_payload, dict) and error_payload.get("error_message")
            else str(error_payload or "unknown background follow-up failure")
        )
        logger.error(
            "Background completion follow-up run failed",
            data={
                "job_id": job_id,
                "conversation_id": conversation_id,
                "role": role,
                "tool_name": tool_name,
                "tool_call_id": tool_call_id,
                "error": error_message,
            },
        )
        raise RuntimeError(error_message)
    if follow_up.skipped:
        return
    if goal_context is not None and follow_up.root_call_id is not None:
        from framework.services.goal_checkpoint_controller import checkpoint_active_goal_after_completed_run_result
        from framework.services.goal_turn_contract import enforce_goal_turn_contract

        await checkpoint_active_goal_after_completed_run_result(
            conversation_id=conversation_id,
            root_call_id=follow_up.root_call_id,
            goal_id=goal_context.snapshot.goal.id,
            expected_goal_version=goal_context.snapshot.goal.version,
        )
        await enforce_goal_turn_contract(goal_context.snapshot.goal.id, follow_up.root_call_id)


def child_message_wake_seed_part_id(job_id: str, seq: int) -> str:
    """Deterministic id of the root-scope seed part the interim wake persists.

    ``message_parent`` reads this id back after a ``send_and_wait`` timeout to tell
    "the parent turn ran but did not reply" (seed present) from "the wake never
    ran" (seed absent), so the waiting child gets a distinguishable no-reply
    signal instead of guessing.
    """
    return f"msg_childmsg_{job_id}_{seq}"


async def wake_parent_with_child_message(
    *,
    job_id: str,
    conversation_id: str,
    sub_agent_name: str,
    child_call_id: str,
    message: str,
    wants_reply: bool,
    seq: int,
    child_is_terminal: bool = False,
) -> None:
    """Wake the parent with an interim message a sub-agent sent it.

    Distinct from the completion follow-up (``_trigger_agent_background_follow_up``):
    this replays a mid-run message, not terminal results. Durable delivery can
    occur after the child has finished, so the prompt never assumes a
    non-terminal status. The wake seed is a
    root-scope ``ui_hidden`` user part (it never becomes a timeline-visible
    turn); the message itself is persisted separately in the child's own scope
    by the calling tool so it renders in that sub-agent's container transcript.

    ``seq`` makes the seed part id unique per message so successive interim
    messages from the same child never collide with each other or with the
    completion seed (``msg_bg_{job_id}``).
    """
    reply_instruction = (
        "This is a delayed notification from a sub-agent that has already finished. Take the message into account, "
        "but do not attempt to reply to the completed task."
        if child_is_terminal
        else "The sub-agent requested a reply when it sent this message. Call "
        f"message_sub_agent(task_id={job_id!r}, message=...) with your answer or decision if the task still accepts "
        "messages. If it has already finished, treat this as a delayed notification instead of claiming it remains "
        "blocked."
        if wants_reply
        else "Take it into account. Reply with message_sub_agent(task_id=...) only if the task is still active and "
        "needs guidance."
    )
    child_state = "has already finished" if child_is_terminal else "requested a parent wake"
    follow_up_prompt = (
        f"The {sub_agent_name} sub-agent you delegated to ({child_state}) sent you a message:\n"
        f'"{message}"\n'
        f"- task_id: {job_id}\n"
        f"- call_id: {child_call_id}\n\n"
        f"{reply_instruction} "
        "Only surface something to the user's main chat if they need to know it now; otherwise just handle the "
        "sub-agent without writing to the user timeline."
    )

    # Acquire the interim-wake semaphore HERE, inside the detached wake task, so
    # it caps how many parent-wake turns run at once without ever blocking the
    # child's calling path (the child fired this task and returned). Sub-agent
    # completion follow-ups never pass through here, so they stay bounded only by
    # the batch worker pool.
    async with interim_wake_slot():
        follow_up = await trigger_agent_follow_up(
            conversation_id=conversation_id,
            prompt=follow_up_prompt,
            seed_part_id=child_message_wake_seed_part_id(job_id, seq),
            trigger_type="background_sub_agent_message",
            trigger_display=f"{sub_agent_name} sent a message",
            call_id_prefix="agent_childmsg_follow_up",
            # ``fully_hidden`` suppresses the timeline event chip entirely: an
            # interim child→parent message must not surface a "X sent a message"
            # row in the main timeline (it lives only in the sub-agent container).
            # The completion follow-up keeps its chip (it does not set this flag).
            extra_metadata={"child_call_id": child_call_id, "task_id": job_id, "fully_hidden": True},
            run_on_duplicate_seed=False,
            run_on_incomplete_duplicate_seed=True,
            run_kwargs={
                # Give the woken parent its full toolset (selected_tools omitted ⇒
                # full set, see Agent._resolve_selected_tool_definitions) so it
                # can actually respond — at minimum message_sub_agent /
                # stop_sub_agent / get_sub_agent_progress to continue the
                # dialogue, plus its own tools to answer substantive clarifying
                # questions. Decoupling send_and_wait (the child polls without
                # holding the conversation mutex) makes handing the parent
                # message_sub_agent deadlock-safe. Reflection stays off
                # for a focused reply turn.
                "enable_reflection": False,
            },
        )
    if follow_up.failed:
        error_payload = follow_up.error or {}
        error_message = (
            str(error_payload.get("error_message"))
            if isinstance(error_payload, dict) and error_payload.get("error_message")
            else str(error_payload or "unknown parent wake follow-up failure")
        )
        logger.error(
            "Parent wake follow-up run failed",
            data={
                "job_id": job_id,
                "conversation_id": conversation_id,
                "sub_agent_name": sub_agent_name,
                "child_call_id": child_call_id,
                "wants_reply": wants_reply,
                "error": error_message,
            },
        )
        raise RuntimeError(error_message)


async def process_child_message_wake_job(
    *,
    job_id: str,
    child_job_id: str,
    conversation_id: str,
    sub_agent_name: str,
    child_call_id: str,
    message: str,
    wants_reply: bool,
    seq: int,
) -> None:
    """Run a persisted child-to-parent wake without holding an outbox lock."""
    try:
        started = await mark_processing(job_id)
    except (TypeError, ValueError, RuntimeError):
        logger.warning(f"mark_processing raised for child-message wake job {job_id}", exc_info=True)
        return
    if not started:
        logger.info("Skipping child-message wake job because it is not queued", extra={"job_id": job_id})
        return

    heartbeat_stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(
        _heartbeat_processing_lease(job_id=job_id, role="child-message-wake", stop_event=heartbeat_stop),
        name=f"child_message_wake_heartbeat_{job_id}",
    )
    try:
        child_status = await get_status(child_job_id)
        child_is_terminal = bool(child_status) and is_terminal_async_job_status(child_status.get("status"))
        effective_wants_reply = wants_reply and not child_is_terminal
        await wake_parent_with_child_message(
            job_id=child_job_id,
            conversation_id=conversation_id,
            sub_agent_name=sub_agent_name,
            child_call_id=child_call_id,
            message=message,
            wants_reply=effective_wants_reply,
            seq=seq,
            child_is_terminal=child_is_terminal,
        )
        await save_results(job_id, _single_result(True, {"status": "completed"}))
        await mark_completed(job_id)
    except Exception as exc:  # noqa: BLE001 - worker must persist terminal state for visibility.
        if await retry_processing_job(job_id, str(exc), max_attempts=CHILD_MESSAGE_WAKE_JOB_MAX_ATTEMPTS):
            logger.warning(
                "Child-message wake job failed and was requeued",
                event="child_message_wake_job_requeued",
                data={
                    "job_id": job_id,
                    "child_job_id": child_job_id,
                    "conversation_id": conversation_id,
                    "error_type": type(exc).__name__,
                },
                exc_info=True,
            )
            return
        logger.error(
            "Child-message wake job failed",
            event="child_message_wake_job_failed",
            data={
                "job_id": job_id,
                "child_job_id": child_job_id,
                "conversation_id": conversation_id,
                "error_type": type(exc).__name__,
            },
            exc_info=True,
        )
        with contextlib.suppress(Exception):
            await save_results(
                job_id,
                _single_result(False, {"error_message": str(exc), "error_type": type(exc).__name__}),
            )
        await mark_failed(job_id, str(exc))
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


async def _resolve_scheduled_sleep_origin(
    *,
    conversation_id: str,
    tool_call_id: str,
) -> str | None:
    """
    Resolve whether a scheduled sleep originated from root agent or sub-agent.

    Returns the sub-agent name if the sleep was called inside a sub-agent,
    or None if it was called by the root agent.

    Uses persisted call graph in conversation_parts:
    - sleep tool request part id == tool_call_id
    - parent marker part id == parent_call_id (if present)
    - parent marker part_type == "sub_agent_request" => sub-agent-origin sleep
    """
    db = await get_database()

    sleep_parts = await db.get_parts_by_call_id(tool_call_id)
    sleep_marker = next((p for p in sleep_parts if p.id == tool_call_id), None)
    if not sleep_marker:
        raise ValueError(
            f"Invariant violation: missing scheduled sleep execution part '{tool_call_id}' "
            f"(conversation_id={conversation_id})."
        )
    if sleep_marker.conversation_id != conversation_id:
        raise ValueError(
            "Invariant violation: scheduled sleep execution part belongs to a different conversation "
            f"(tool_call_id={tool_call_id}, expected_conversation_id={conversation_id}, "
            f"actual_conversation_id={sleep_marker.conversation_id})."
        )

    parent_call_id = sleep_marker.parent_call_id
    if not isinstance(parent_call_id, str) or not parent_call_id.strip():
        return None
    parent_call_id = parent_call_id.strip()

    parent_parts = await db.get_parts_by_call_id(parent_call_id)
    parent_marker = next((p for p in parent_parts if p.id == parent_call_id), None)
    if not parent_marker:
        return None

    if parent_marker.conversation_id != conversation_id:
        raise ValueError(
            "Invariant violation: parent marker part belongs to a different conversation "
            f"(parent_call_id={parent_call_id}, expected_conversation_id={conversation_id}, "
            f"actual_conversation_id={parent_marker.conversation_id})."
        )
    if parent_marker.part_type != "sub_agent_request":
        return None

    sub_agent_name = str(parent_marker.tool_name or "").strip()
    if not sub_agent_name:
        raise ValueError(
            "Invariant violation: sub-agent marker part missing tool_name "
            f"(parent_call_id={parent_call_id}, conversation_id={conversation_id})."
        )
    return sub_agent_name


def _result_text_for_background_message(result: Any, *, fallback: str) -> str:
    """Convert sub-agent result into visible assistant text."""
    if isinstance(result, str):
        text = result.strip()
        return text or fallback
    if isinstance(result, dict):
        for key in ("result", "content", "message"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if result is None:
        return fallback
    text = str(result).strip()
    return text or fallback


async def _trigger_sub_agent_scheduled_sleep_follow_up(
    *,
    job_id: str,
    conversation_id: str,
    tool_call_id: str,
    sub_agent_name: str,
    follow_up_prompt: str,
    trigger_display: str,
) -> None:
    """
    Resume a sub-agent sleep in sub-agent scope and persist a background response.

    This preserves sub-agent scoped memory while still producing a root-level
    assistant message for the chat timeline.
    """
    conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation or not conversation.agent_id:
        raise ValueError(
            f"Conversation '{conversation_id}' is missing an agent_id required for scheduled sleep follow-up."
        )

    from framework.agents.agent_factory import AgentFactory

    main_agent = await AgentFactory.create_from_db(conversation.agent_id)
    available_sub_agents = main_agent.list_sub_agents()
    if sub_agent_name not in available_sub_agents:
        raise ValueError(
            f"Invariant violation: sub-agent '{sub_agent_name}' is not registered on root agent "
            f"'{main_agent.name}' for conversation '{conversation_id}'. "
            f"Available sub-agents: {available_sub_agents}"
        )

    # Access by name after registration check above.
    sub_agent = main_agent.sub_agents.get(sub_agent_name)
    if sub_agent is None:
        raise ValueError(
            f"Invariant violation: sub-agent '{sub_agent_name}' missing instance after registration check."
        )

    start_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=2)
    root_call_id = build_call_id("scheduled_sleep_parent")
    sub_agent_call_id = build_call_id("scheduled_sleep_subagent")

    await ExecutionService.start_execution_part(
        call_id=sub_agent_call_id,
        conversation_id=conversation_id,
        tool_name=sub_agent_name,
        part_type="sub_agent_request",
        input_data={"message": follow_up_prompt, "source": "scheduled_sleep"},
        parent_call_id=root_call_id,
        root_call_id=root_call_id,
        seq=start_seq,
    )
    delegated_part = await ExecutionService.record_delegated_query(
        conversation_id=conversation_id,
        parent_call_id=sub_agent_call_id,
        root_call_id=root_call_id,
        content=follow_up_prompt,
        seq=start_seq + 1,
    )

    scoped_history = await get_sub_agent_scoped_history_cached(
        conversation_id=conversation_id,
        tool_name=sub_agent_name,
        before_seq=start_seq,
    )

    part_completed = False
    try:
        runner = _sub_agent_runner(
            sub_agent,
            message=follow_up_prompt,
            call_id=sub_agent_call_id,
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            stream=False,
            verbose=False,
            conversation_id=conversation_id,
            message_id=delegated_part.id,
            conversation_history=scoped_history,
            initial_seq=start_seq + 2,
            selected_tools=[],
            enable_reflection=False,
        )
        sub_agent_result, sub_agent_status = await _consume_background_runner_events(
            runner=runner,
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            job_id=job_id,
            role="sub-agent",
            tool_call_id=sub_agent_call_id,
        )

        parent_result = sub_agent_result_for_parent(sub_agent_result)
        tool_result_artifact_ids(parent_result)
        output_data = background_result_output_data(parent_result)
        if sub_agent_status != "completed":
            terminal_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
            await ExecutionService.complete_execution_part(
                part_id=sub_agent_call_id,
                output_data=output_data,
                error_info=None if sub_agent_status == "cancelled" else output_data,
                status=sub_agent_status,
                seq=terminal_seq,
            )
            part_completed = True
            raise RuntimeError(
                "Scheduled sleep sub-agent resume failed "
                f"(conversation_id={conversation_id}, tool_call_id={tool_call_id}, "
                f"sub_agent={sub_agent_name}): {sub_agent_result}"
            )

        terminal_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=2)
        await ExecutionService.complete_execution_part(
            part_id=sub_agent_call_id,
            output_data=output_data,
            error_info=None,
            status="completed",
            seq=terminal_seq,
        )
        part_completed = True

        response_text = _result_text_for_background_message(sub_agent_result, fallback=follow_up_prompt)
        await ExecutionService.record_agent_text_segment(
            conversation_id=conversation_id,
            call_id=root_call_id,
            parent_call_id=None,
            root_call_id=root_call_id,
            content=response_text,
            seq=terminal_seq + 1,
            extra_metadata={
                "background": True,
                "trigger_type": "scheduled_sleep",
                "trigger_display": trigger_display,
                "sub_agent_name": sub_agent_name,
                "source": "scheduled_sleep_sub_agent_resume",
                "job_id": job_id,
            },
        )
    except Exception:
        if not part_completed:
            with contextlib.suppress(Exception):
                terminal_seq = await ConversationService.reserve_conversation_part_seq_block(
                    conversation_id, block_size=1
                )
                await ExecutionService.complete_execution_part(
                    part_id=sub_agent_call_id,
                    output_data={"error_message": "Unhandled exception during scheduled sleep sub-agent resume"},
                    error_info={"error_message": "Unhandled exception during scheduled sleep sub-agent resume"},
                    status="failed",
                    seq=terminal_seq,
                )
        raise


async def _trigger_scheduled_sleep_follow_up(
    *,
    job_id: str,
    conversation_id: str,
    tool_call_id: str,
    scheduled_seconds: int,
    elapsed_seconds: int,
    note: str,
    follow_up_prompt: str,
    trigger_display: str,
) -> None:
    """Route scheduled sleep wake-up follow-up to root agent or sub-agent origin."""
    sub_agent_name = await _resolve_scheduled_sleep_origin(
        conversation_id=conversation_id,
        tool_call_id=tool_call_id,
    )

    if sub_agent_name is not None:
        await _trigger_sub_agent_scheduled_sleep_follow_up(
            job_id=job_id,
            conversation_id=conversation_id,
            tool_call_id=tool_call_id,
            sub_agent_name=sub_agent_name,
            follow_up_prompt=follow_up_prompt,
            trigger_display=trigger_display,
        )
        return

    await _trigger_agent_background_follow_up(
        job_id=job_id,
        conversation_id=conversation_id,
        role="sleep",
        tool_name="sleep",
        tool_call_id=tool_call_id,
        success=True,
        result={
            "status": "sleep_elapsed",
            "scheduled_seconds": scheduled_seconds,
            "elapsed_seconds": elapsed_seconds,
            "note": note,
        },
        trigger_type="scheduled_sleep",
        trigger_display=trigger_display,
        follow_up_prompt=follow_up_prompt,
    )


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
        if event.type == EventType.END and isinstance(event.content, dict):
            background_result = event.content.get("result")
            _, metadata_status = terminal_outcome_from_metadata(
                event.metadata.additional_data if event.metadata else None
            )
            status = metadata_status or (
                "failed"
                if isinstance(background_result, dict) and background_result.get("success") is False
                else "completed"
            )
        elif event.type == EventType.ERROR:
            background_result = event.content
            status = "failed"
    return background_result, status


def _sub_agent_runner(sub_agent: Any, *, message: str, **kwargs: Any) -> Any:
    """Use the SubAgent tool adapter when present; fall back for protocol fakes in tests."""
    execute_as_tool = getattr(sub_agent, "execute_as_tool", None)
    if callable(execute_as_tool):
        return execute_as_tool(message=message, **kwargs)
    return sub_agent.run(input=message, **kwargs)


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
) -> AsyncIterator[Event]:
    tool_args = parse_tool_input_to_args(tool_name=tool_name, raw_input=raw_args)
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
        display_metadata=display_metadata,
        validate_modified_arguments=lambda updated: _validate_sub_agent_approval_arguments(
            sub_agent,
            tool_name=tool_name,
            arguments=updated,
        ),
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
    approved_raw_args = json.dumps(tool_args, ensure_ascii=False)
    child_id = getattr(sub_agent, "_db_agent_id", None) or getattr(sub_agent, "id", None)
    if parent_agent_id is not None and child_id is None:
        raise RuntimeError(f"Sub-agent '{tool_name}' has no resolvable agent id")
    execution_guard_context = (
        execution_guard(
            parent_agent_id=parent_agent_id,
            child_agent_ids={str(child_id)},
            expected_relationship_fingerprints=expected_relationship_fingerprints,
        )
        if parent_agent_id is not None and child_id is not None
        else None
    )
    if execution_guard_context is None:
        async for event in _sub_agent_runner(sub_agent, message=approved_raw_args, **runner_kwargs):
            yield event
        return
    async with execution_guard_context:
        async for event in _sub_agent_runner(sub_agent, message=approved_raw_args, **runner_kwargs):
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
                raise OperationCancelled(tool_call_id)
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
    job_id: str,
    role: str,
    stop_event: asyncio.Event,
    interval_seconds: float | None = None,
) -> None:
    """Keep long-running async jobs from being reclaimed by stale recovery."""
    interval = interval_seconds or ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS
    while True:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            return
        except asyncio.TimeoutError:
            try:
                refreshed = await refresh_processing_lease(job_id)
            except Exception as exc:  # noqa: BLE001 - heartbeat failure should not kill the running job
                logger.warning(
                    f"Failed to refresh background {role} job processing lease",
                    extra={"job_id": job_id, "error": str(exc)},
                )
                continue
            if not refreshed:
                logger.warning(
                    f"Background {role} job processing lease was not refreshed",
                    extra={"job_id": job_id},
                )
                return


async def _finalize_background_job(
    *,
    job_id: str,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    role: str,
    success: bool,
    background_result: Any,
    terminal_status: str | None = None,
) -> None:
    output_data = background_result_output_data(background_result)
    terminal_status = terminal_status or (
        "cancelled" if _is_cancelled_result(background_result) else ("completed" if success else "failed")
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
                terminal_applied = await mark_completed(job_id)
            except (ValueError, TypeError, RuntimeError) as exc:
                logger.error(
                    f"Failed to mark background {role} job completed",
                    extra={"job_id": job_id, "error": str(exc)},
                )
        else:
            try:
                terminal_applied = await mark_failed(job_id, str(background_result))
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
        parts = await db.get_parts_by_call_id(tool_call_id)
        request_part = next((p for p in parts if p.id == tool_call_id), None)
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
        )

    terminal_applied = False
    outbox_id: str | None = None
    try:
        async with db.async_session_factory() as session:
            try:
                terminal_applied = await mark_async_job_terminal_in_session(
                    session,
                    job_id=job_id,
                    status=terminal_status,
                    error=terminal_error,
                )
                if not terminal_applied:
                    await session.rollback()
                else:
                    completed_part = await ExecutionService.complete_execution_part(
                        part_id=tool_call_id,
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
) -> None:
    """Shared lifecycle for background tool and sub-agent jobs.

    Handles: mark_processing, run → await result, save_results,
    error/cancel/timeout handling, _finalize_background_job, deregister_call.
    """
    background_result: Any = None
    success = False
    background_terminal_status: str | None = None
    scheduler_cancelled = False
    heartbeat_stop = asyncio.Event()
    heartbeat_task: asyncio.Task[None] | None = None
    try:
        started = await mark_processing(job_id)
    except (ValueError, TypeError, RuntimeError):
        logger.warning(f"mark_processing raised for {role} job {job_id}; cleaning up", exc_info=True)
        with contextlib.suppress(Exception):
            if hasattr(runner, "aclose"):
                await runner.aclose()
        await deregister_call(tool_call_id)
        return
    if not started:
        with contextlib.suppress(Exception):
            if hasattr(runner, "aclose"):
                await runner.aclose()
        await deregister_call(tool_call_id)
        logger.info(
            f"Skipping background {role} job because job is not queued",
            extra={"job_id": job_id, "tool_call_id": tool_call_id},
        )
        return
    try:
        await ExecutionService.update_execution_part_status(tool_call_id, "running")
    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(f"Failed to mark {role} job as running (tool_call_id={tool_call_id}): {e}")
    heartbeat_task = asyncio.create_task(
        _heartbeat_processing_lease(job_id=job_id, role=role, stop_event=heartbeat_stop),
        name=f"batch_job_heartbeat_{job_id}",
    )
    try:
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
                    "error_type": background_result.get("error_type") if isinstance(background_result, dict) else None,
                },
            )
        await save_results(
            job_id,
            _single_result(success, background_result, status=result_status),
        )
    except OperationCancelled:
        background_terminal_status = "cancelled"
        background_result = {
            "cancelled": True,
            "status": "cancelled",
            "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
        }
        try:
            await save_results(job_id, _single_result(False, background_result, status="cancelled"))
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
            await save_results(job_id, _single_result(False, background_result))
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Failed to save timeout result for {role} job {job_id}: {e}")
    except asyncio.CancelledError:
        scheduler_cancelled = True
        logger.warning(
            f"Background {role} job cancelled externally (CancelledError)",
            extra={"job_id": job_id, "tool_call_id": tool_call_id, "tool_name": tool_name},
        )
        raise
    except (ToolExecutionError, ValueError, TypeError, RuntimeError) as exc:
        background_terminal_status = "failed"
        background_result = {
            "error_message": str(exc),
            "error_type": getattr(exc, "error_type", type(exc).__name__),
        }
        try:
            await save_results(job_id, [{"index": 0, "success": False, "result": None, "error": str(exc)}])
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Failed to save error result for {role} job {job_id}: {e}")
    finally:
        heartbeat_stop.set()
        if heartbeat_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
        try:
            if not scheduler_cancelled:
                await _finalize_background_job(
                    job_id=job_id,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    conversation_id=conversation_id,
                    role=role,
                    success=success,
                    background_result=background_result,
                    terminal_status=background_terminal_status,
                )
        finally:
            await deregister_call(tool_call_id)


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
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    reasoning_effort: str | None = None,
    voice: str | None = None,
    style: str | None = None,
    verbosity: str | None = None,
    skip_initial_pending_injection_check: bool = False,
    mcp_use_user_credential: bool = False,
    persist_trace_phases: bool = False,
    request_context: RuntimeContext | None = None,
    approval_config: ApprovalConfig | None = None,
    timeout_seconds: float = BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
    parent_agent_id: str | None = None,
    expected_relationship_fingerprints: dict[str, str] | None = None,
) -> None:
    """Execute a queued background sub-agent job and persist terminal state."""
    cancellation_token = await register_call(tool_call_id)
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
            "stream": False,
            "verbose": False,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "conversation_history": scoped_history,
            "depth": depth,
            "initial_seq": initial_seq,
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "top_p": top_p,
            "frequency_penalty": frequency_penalty,
            "presence_penalty": presence_penalty,
            "reasoning_effort": reasoning_effort,
            "voice": voice,
            "style": style,
            "verbosity": verbosity,
            "skip_initial_pending_injection_check": skip_initial_pending_injection_check,
            "mcp_use_user_credential": mcp_use_user_credential,
            "persist_trace_phases": persist_trace_phases,
            "request_context": request_context,
            "cancellation_token": cancellation_token,
        }
        if "blocking" in getattr(sub_agent, "control_field_names", frozenset()):
            runner_kwargs["blocking"] = False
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
            )
        else:
            runner = _sub_agent_runner(
                sub_agent,
                message=raw_args,
                **runner_kwargs,
            )
            if parent_agent_id is not None:
                child_id = getattr(sub_agent, "_db_agent_id", None) or getattr(sub_agent, "id", None)
                if child_id is None:
                    raise RuntimeError(f"Sub-agent '{tool_name}' has no resolvable agent id")
                unguarded_runner = runner

                async def _guarded_runner() -> AsyncIterator[Event]:
                    async with execution_guard(
                        parent_agent_id=parent_agent_id,
                        child_agent_ids={str(child_id)},
                        expected_relationship_fingerprints=expected_relationship_fingerprints,
                    ):
                        async for event in unguarded_runner:
                            yield event

                runner = _guarded_runner()
    except Exception:
        await deregister_call(tool_call_id)
        raise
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
    persist_trace_phases: bool = False,
    timeout_seconds: float = BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
    tool_assignment_agent_id: str | None = None,
    expected_tool_fingerprints: dict[str, str] | None = None,
) -> None:
    """Execute a queued background tool job and persist terminal state."""
    cancellation_token = await register_call(tool_call_id)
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
        if has_approval_config_override:
            run_kwargs["approval_config_override"] = approval_config_override
        if tool_assignment_agent_id is not None:
            run_kwargs["execution_guard"] = execution_guard(
                agent_id=tool_assignment_agent_id,
                tool_names={tool_name},
                expected_tool_fingerprints=expected_tool_fingerprints,
            )
        runner = tool_obj.run(**run_kwargs)
    except Exception:
        await deregister_call(tool_call_id)
        raise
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
    )


async def _finalize_kb_ingest_job(job_id: str) -> tuple[int, int]:
    status_counts = await count_item_statuses(job_id)
    total = sum(status_counts.values())
    errors = int(status_counts.get("failed", 0))
    completed = int(status_counts.get("completed", 0))
    if total and errors == total:
        await mark_failed(job_id, f"All {errors} items failed")
    else:
        await mark_completed(job_id)
    return completed, errors


async def process_kb_ingest_job(
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str,
) -> None:
    """Process a KB document ingestion batch job.

    Each batch_job_item contains an s3_key to ingest into a KB.
    Downloads from S3, chunks, embeds, and stores in pgvector.
    """
    from framework.database.connection import set_current_tenant
    from framework.knowledge.knowledge_base import KnowledgeBase

    set_current_tenant(tenant_id)
    started = await mark_processing(job_id)
    if not started:
        logger.info(
            "Skipping KB ingest job because job is not queued",
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
        return
    heartbeat_stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(
        _heartbeat_processing_lease(job_id=job_id, role="kb_ingest", stop_event=heartbeat_stop),
        name=f"kb_ingest_heartbeat_{job_id}",
    )

    try:
        kb_id = request_payload.get("kb_id")
        if not kb_id:
            await mark_failed(job_id, "Missing kb_id in job payload")
            return

        kb = await KnowledgeBase.load_from_database(kb_id)
        if not kb:
            await mark_failed(job_id, f"Knowledge base '{kb_id}' not found")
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
                    completed, errors = await _finalize_kb_ingest_job(job_id)
                    logger.info(f"KB ingest job {job_id}: {completed} ingested, {errors} errors")
                    return
                await mark_failed(job_id, "KB ingest job has no item checkpoints to process")
                return
            else:
                pending_sources = [(item.index, item.data.get("s3_key")) for item in pending_items]

            page_results: list[dict[str, Any]] = []
            for idx, s3_key in pending_sources:
                try:
                    if not isinstance(s3_key, str) or not s3_key.strip():
                        raise ValueError("Missing s3_key for KB ingest item")
                    result = await kb.add_content(s3_key=s3_key.strip(), force_reprocess=True)
                    record = {"index": idx, "success": True, "result": result, "error": None}
                except Exception as e:
                    logger.error(f"KB ingest failed for {s3_key}: {e}", exc_info=True)
                    record = {"index": idx, "success": False, "result": None, "error": str(e)}
                page_results.append(record)
                processed_any = True
                if not await refresh_processing_lease(job_id):
                    await save_results(job_id, page_results)
                    logger.info(
                        "Stopping KB ingest job because the processing lease is no longer active",
                        extra={"job_id": job_id, "tenant_id": tenant_id},
                    )
                    return
            await save_results(job_id, page_results)

        completed, errors = await _finalize_kb_ingest_job(job_id)
        logger.info(f"KB ingest job {job_id}: {completed} ingested, {errors} errors")
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


async def process_kb_refresh_job(
    *,
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str,
) -> None:
    """Delegate durable KB refresh processing to the knowledge domain service."""
    from framework.knowledge.refresh import process_kb_refresh_job as run_refresh

    heartbeat_stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(
        _heartbeat_processing_lease(job_id=job_id, role="kb_refresh", stop_event=heartbeat_stop),
        name=f"kb_refresh_heartbeat_{job_id}",
    )
    try:
        await run_refresh(job_id=job_id, request_payload=request_payload, tenant_id=tenant_id)
    finally:
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


__all__ = [
    "process_batch_job",
    "process_provider_batch_submission",
    "poll_submitted_provider_batch_job",
    "process_async_job",
    "process_goal_continuation_follow_up_job",
    "process_goal_start_follow_up_job",
    "process_goal_system_recheck_job",
    "process_goal_checkpoint_after_run_job",
    "process_artifact_goal_follow_up_job",
    "process_sub_agent_job",
    "process_tool_job",
    "process_kb_ingest_job",
    "process_kb_refresh_job",
    "wake_parent_with_child_message",
    "_trigger_scheduled_sleep_follow_up",
]
