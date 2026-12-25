"""Capture the provider charge plan and reserve the funded attempt before dispatch."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from agentflow_core.budget import funder_admission, funder_runtime
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.errors import (
    BudgetEnforcementUnavailable,
    BudgetLimitReached,
    RunBudgetReached,
    UserBudgetLimitReached,
)
from agentflow_core.budget.funder_authority import AuthorityUnavailable, ReservationDenied
from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.budget.request_price_ceiling import estimate_provider_batch_reservation, request_output_limit
from agentflow_core.budget.run_budget import RunReservationDenied
from agentflow_core.budget.user_redis import UserReservationDenied
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.context.usage import get_usage_principal_id, get_usage_principal_type
from agentflow_core.database import connection
from agentflow_core.database.connection import get_async_session
from agentflow_core.llm.billing.attempt_price_snapshot import snapshot_provider_rate_card
from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card
from agentflow_core.llm.billing.errors import LLMUsageAccountingError, ModelPricingMissingError
from agentflow_core.llm.billing.model_spec_pricing import published_catalog_rate_card
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_rate_cards import ProviderRateCardPricingError
from agentflow_core.llm.billing.provider_receipts import requires_exact_provider_cost_receipt
from agentflow_core.llm.billing.request_price_ceiling import image_request_estimate, price_request_reservation
from agentflow_core.llm.billing.usage_recording import (
    _resolve_usage_conversation_id,
    require_provider_execution_accounting,
)
from agentflow_core.llm.model_registry import get_canonical_model_id, get_model_context_window
from agentflow_core.llm.usage_helpers import count_local_tokens
from agentflow_core.model_requests.provider_request import provider_request_digest
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext, get_current_budget_context
from agentflow_core.usage_attribution import verified_provider_attribution
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceSnapshot
from agentflow_core.utils.decimal_format import canonical_decimal

logger = get_logger()


# The dispatch operation of one native provider batch submission; it is priced
# as ``chat_completion`` and admitted as the sum of its items.
PROVIDER_BATCH_DISPATCH_OPERATION = "provider_batch"


async def arm_provider_dispatch_accounting(
    *,
    tenant_id: str | None,
    model: str,
    usage_event_key: str,
    operation: str = "chat_completion",
    provider_request_id: str | None = None,
    charge_plan: ProviderChargePlan | None = None,
    price_snapshot: AttemptPriceSnapshot | None = None,
    request_params: Mapping[str, Any] | None = None,
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
    context: Any | None = None,
) -> ProviderDispatchAttempt:

    agent_attribution = await verified_provider_attribution(context)
    if tenant_id is None:
        raise BudgetEnforcementUnavailable("Redis admission requires a tenant before provider dispatch")
    require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
    principal = get_auth_principal()
    if principal is not None and principal.tenant_name != tenant_id:
        raise LLMUsageAccountingError("Provider dispatch tenant does not match the authenticated principal")
    funding_context = _budget_context_for_provider_attempt(context)
    funding = AttemptFundingEvidence(
        tenant_id=tenant_id,
        captured_at=datetime.now(timezone.utc),
        context=funding_context,
        user_id=get_usage_principal_id(budget_context=funding_context),
        principal_type=get_usage_principal_type(budget_context=funding_context),
        run_budget=principal.runtime_run_budget if principal is not None else None,
    )
    budget_log_data = {
        "tenant_id": tenant_id,
        "usage_event_key": usage_event_key,
        "operation": operation,
    }
    logger.info(
        "Provider budget admission started",
        event="chat_budget_admission_started",
        data=budget_log_data,
    )

    try:
        admission_authority = funder_runtime.runtime_authority()
        if funding.context is None:
            raise AuthorityUnavailable("Redis admission requires a trusted funding context")
    except AuthorityUnavailable as exc:
        # Without enrollment an uncertain provider outcome cannot retain a hold
        # and would hard-stop recovery of every paid operation in this pool.
        _log_admission_blocked(budget_log_data, exc)
        raise BudgetEnforcementUnavailable(str(exc)) from exc
    if charge_plan is None:
        raise LLMUsageAccountingError("Provider dispatch evidence requires a captured charge plan")
    canonical_model = get_canonical_model_id(model) or model
    canonical_requested_model = (
        get_canonical_model_id(requested_model_name) or requested_model_name
        if requested_model_name
        else canonical_model
    )
    canonical_resolved_model = get_canonical_model_id(resolved_model_name or model) or resolved_model_name or model
    provider = charge_plan.provider
    billing_scope_id = charge_plan.billing_scope_id
    credential_version_id = charge_plan.credential_version_id
    price_snapshot = _capture_attempt_price_snapshot(
        charge_plan=charge_plan,
        price_snapshot=price_snapshot,
        model=model,
        canonical_model=canonical_model,
    )

    try:
        price_snapshot, reservation_estimate, reservation_ceiling = await _price_dispatch_reservation(
            operation=operation,
            price_snapshot=price_snapshot,
            request_params=request_params,
            canonical_model=canonical_model,
        )
    except AuthorityUnavailable as exc:
        _log_admission_blocked(budget_log_data, exc)
        raise BudgetEnforcementUnavailable(str(exc)) from exc
    dispatch_evidence = {
        "agent_attribution": agent_attribution,
        "funding": funding.model_dump(mode="json", by_alias=True),
        "provider": provider,
        "model_name": canonical_model,
        "requested_model_name": canonical_requested_model or canonical_model,
        "resolved_model_name": canonical_resolved_model,
        "operation": operation,
        "pricing_operation": charge_plan.operation,
        "installation_id": charge_plan.installation_id,
        "billing_scope_id": billing_scope_id,
        "credential_version_id": credential_version_id,
        "principal_type": get_usage_principal_type(),
        "rate_card_id": charge_plan.rate_card_id,
        # Exposure evidence only: uncertainty is never measured spend.
        "reservation_ceiling_usd": reservation_ceiling,
        "price_snapshot": price_snapshot.to_payload(),
        "reservation_estimate": reservation_estimate,
        "provider_request_id": provider_request_id,
        "conversation_id": _resolve_usage_conversation_id(context),
        "request_digest": await asyncio.to_thread(
            provider_request_digest, request_params or {"model": canonical_model}
        ),
    }

    try:
        async with connection.tenant_context(tenant_id):
            attempt = await funder_admission.prepare_and_admit_provider_attempt(
                get_async_session,
                admission_authority,
                tenant_id=tenant_id,
                usage_event_key=usage_event_key,
                dispatch_evidence=dispatch_evidence,
            )
    except ReservationDenied as exc:
        _log_admission_blocked(budget_log_data, exc)
        if isinstance(exc, RunReservationDenied):
            raise RunBudgetReached() from exc
        if isinstance(exc, UserReservationDenied):
            raise UserBudgetLimitReached() from exc
        raise BudgetLimitReached() from exc
    except AuthorityUnavailable as exc:
        _log_admission_blocked(budget_log_data, exc)
        raise BudgetEnforcementUnavailable(str(exc)) from exc
    logger.info(
        "Provider budget admission permitted dispatch; provider completion is not yet confirmed",
        event="chat_budget_dispatch_permitted",
        data={
            **budget_log_data,
            "attempt_id": attempt.attempt_id,
        },
    )
    return attempt


def _log_admission_blocked(budget_log_data: Mapping[str, Any], exc: Exception) -> None:
    logger.warning(
        "Provider budget admission blocked",
        event="chat_budget_admission_blocked",
        data={**budget_log_data, "reason": str(exc)},
    )


def _capture_attempt_price_snapshot(
    *,
    charge_plan: ProviderChargePlan,
    price_snapshot: AttemptPriceSnapshot | None,
    model: str,
    canonical_model: str,
) -> AttemptPriceSnapshot:
    """Return the attempt's captured price snapshot, verified against the charge plan."""
    provider = charge_plan.provider
    if charge_plan.requires_price_snapshot:
        price_snapshot = _verified_rate_card_snapshot(
            charge_plan=charge_plan, price_snapshot=price_snapshot, canonical_model=canonical_model
        )
    # A Responses API turn is priced as a chat completion (as for OpenAI's
    # captured plan), so key off the charge plan's operation, not the transport.
    priced_operation = charge_plan.operation
    if (
        price_snapshot is None
        and priced_operation in {"chat_completion", "embedding"}
        and requires_exact_provider_cost_receipt(model)
        and charge_plan.rate_card is None
    ):
        # Published catalog prices estimate the hold only. Keep the charge plan
        # receipt-authoritative: actual settlement still requires the provider's
        # receipt, including when it exceeds this request-sized estimate.
        try:
            if priced_operation == "embedding":
                estimate_card = code_catalog_rate_card(model=model, provider=provider, operation=priced_operation)
            else:
                estimate_card = published_catalog_rate_card(
                    model=model,
                    provider=provider,
                    effective_at=charge_plan.effective_at,
                )
        except ProviderRateCardPricingError as exc:
            raise ModelPricingMissingError(model) from exc
        price_snapshot = snapshot_provider_rate_card(
            rate_card=estimate_card,
            model_name=canonical_model,
            operation=priced_operation,
            request_dimensions=charge_plan.request_dimensions,
            ceiling_usd=Decimal(0),
            conservative=False,
        )
    if price_snapshot is None and charge_plan.rate_card is not None:
        # Preserve the selected rate-card prices before dispatch, not a later
        # control-DB lookup.
        price_snapshot = snapshot_provider_rate_card(
            rate_card=charge_plan.rate_card,
            model_name=canonical_model,
            operation=charge_plan.operation,
            request_dimensions=charge_plan.request_dimensions,
            ceiling_usd=Decimal(0),
            conservative=False,
        )
    if price_snapshot is not None and (
        price_snapshot.provider != provider
        or price_snapshot.model_name != canonical_model
        or price_snapshot.operation != charge_plan.operation
    ):
        raise LLMUsageAccountingError("Attempt price snapshot identity does not match provider dispatch")
    if price_snapshot is None:
        raise LLMUsageAccountingError("Provider dispatch requires captured reservation prices")
    return price_snapshot


def _verified_rate_card_snapshot(
    *,
    charge_plan: ProviderChargePlan,
    price_snapshot: AttemptPriceSnapshot | None,
    canonical_model: str,
) -> AttemptPriceSnapshot:
    """Snapshot (or verify) the charge plan's own rate schedule for a plan that requires one."""
    if charge_plan.rate_card is None:
        raise LLMUsageAccountingError("Extension-priced Bedrock dispatch requires a captured rate schedule")
    if price_snapshot is None:
        price_snapshot = snapshot_provider_rate_card(
            rate_card=charge_plan.rate_card,
            model_name=canonical_model,
            operation=charge_plan.operation,
            request_dimensions=charge_plan.request_dimensions,
            ceiling_usd=Decimal(0),
            conservative=False,
            preserve_exact_bedrock_model=charge_plan.pricing_authority == "extension_model_spec",
        )
    if (
        price_snapshot.source_reference != charge_plan.rate_card.rate_card_id
        or price_snapshot.source_digest != charge_plan.rate_card.digest
        or price_snapshot.source_version != charge_plan.rate_card.source_version
        or price_snapshot.source_effective_at != charge_plan.rate_card.effective_from
        or price_snapshot.request_dimensions != charge_plan.request_dimensions
    ):
        raise LLMUsageAccountingError("Attempt price snapshot does not match the captured charge plan")
    if charge_plan.pricing_authority == "extension_model_spec" and (
        charge_plan.extension_pricing_digest is None
        or price_snapshot.source_reference != f"extension-model-spec:{charge_plan.extension_pricing_digest}"
    ):
        raise LLMUsageAccountingError("Attempt price snapshot does not match extension pricing provenance")
    return price_snapshot


async def _price_dispatch_reservation(
    *,
    operation: str,
    price_snapshot: AttemptPriceSnapshot,
    request_params: Mapping[str, Any] | None,
    canonical_model: str,
) -> tuple[AttemptPriceSnapshot, dict[str, Any] | None, str]:
    """Size the reservation for the assembled request.

    Returns the repriced snapshot, the reservation estimate and the canonical
    reservation ceiling. Raises ``AuthorityUnavailable`` when the request cannot
    be estimated.
    """
    params = request_params if request_params is not None else {}
    input_tokens = None
    reservation_estimate = None
    if operation == PROVIDER_BATCH_DISPATCH_OPERATION:
        price_snapshot, reservation_estimate = await _estimate_provider_batch_reservation(
            price_snapshot=price_snapshot, params=params, canonical_model=canonical_model
        )
    elif price_snapshot.operation == "chat_completion":
        input_tokens = await _count_chat_request_input_tokens(params=params, canonical_model=canonical_model)
        reservation_estimate = {
            "input_tokens": input_tokens,
            "output_tokens": request_output_limit(params),
        }
    elif price_snapshot.operation == "image_generation":
        reservation_estimate = image_request_estimate(params)
    if operation != PROVIDER_BATCH_DISPATCH_OPERATION:
        # Always reprice the actual request; an earlier snapshot/hold is not
        # permission to reuse a different request's estimate.
        price_snapshot = price_request_reservation(
            price_snapshot,
            context_window=get_model_context_window(canonical_model),
            request_params=params,
            input_tokens=input_tokens,
        )
    reservation_ceiling = canonical_decimal(price_snapshot.ceiling_usd)
    return price_snapshot, reservation_estimate, reservation_ceiling


async def _estimate_provider_batch_reservation(
    *,
    price_snapshot: AttemptPriceSnapshot,
    params: Mapping[str, Any],
    canonical_model: str,
) -> tuple[AttemptPriceSnapshot, dict[str, Any]]:
    items = params.get("items")
    if (
        not isinstance(items, list)
        or not items
        or any(
            not isinstance(messages, list)
            or not messages
            or any(not isinstance(message, Mapping) for message in messages)
            for messages in items
        )
    ):
        raise AuthorityUnavailable("Provider batch admission requires every item's assembled messages")
    output_tokens = request_output_limit(params)
    try:
        item_input_tokens = await asyncio.to_thread(
            lambda: [
                count_local_tokens(model=canonical_model, messages=messages, default_image_estimate=True)
                for messages in items
            ]
        )
    except Exception as exc:
        raise AuthorityUnavailable("Provider batch admission could not estimate item input tokens") from exc
    reservation_estimate = {"item_input_tokens": item_input_tokens, "output_tokens": output_tokens}
    price_snapshot = estimate_provider_batch_reservation(
        price_snapshot, item_input_tokens=item_input_tokens, output_tokens=output_tokens
    )
    return price_snapshot, reservation_estimate


async def _count_chat_request_input_tokens(*, params: Mapping[str, Any], canonical_model: str) -> int:
    messages = params.get("messages")
    if not isinstance(messages, list) or not messages or any(not isinstance(m, Mapping) for m in messages):
        raise AuthorityUnavailable("Chat admission requires the assembled request messages")
    try:
        # Count after request assembly/compaction, off the event loop.
        # Image estimates must never fetch user URLs during admission.
        return await asyncio.to_thread(
            count_local_tokens,
            model=canonical_model,
            messages=messages,
            tools=params.get("tools"),
            tool_choice=params.get("tool_choice"),
            default_image_estimate=True,
        )
    except Exception as exc:
        raise AuthorityUnavailable("Chat admission could not estimate request input tokens") from exc


def _budget_context_for_provider_attempt(context: Any | None) -> BudgetContext | None:
    explicit = getattr(context, "budget_context", None)
    if isinstance(explicit, BudgetContext):
        return explicit
    ambient = get_current_budget_context()
    if ambient is not None:
        return ambient
    # Fall back to the bound principal, which is where the other two ultimately
    # come from: the middleware resolves it per credential and background
    # workers resolve it when they build theirs. Work that never assembles a
    # request context - sleep-time memory, wiki curation, batch and scheduled
    # jobs - would otherwise be refused for lack of a context that was resolved
    # and available all along.
    #
    # This is not a relaxation. A scoped session's principal carries the
    # subject sealed into its snapshot, so the fallback yields that subject
    # rather than a broader one, and an attempt with no principal at all is
    # still refused.
    principal = get_auth_principal()
    return principal.runtime_budget_context if principal is not None else None
