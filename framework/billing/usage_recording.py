"""Durable recording and attribution of provider usage outcomes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
import uuid
from weakref import WeakKeyDictionary, WeakValueDictionary

from config.settings import DEFAULT_LLM_ACCOUNTING_DB_CONCURRENCY
from framework.billing.bedrock_billing_dimensions import bedrock_pricing_model_id
from framework.billing.errors import LLMUsageAccountingError
from framework.billing.execution_charges import ExecutionCharge, canonical_decimal, require_exact_string
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload, _non_negative_cost
from framework.billing.llm_usage_writer import insert_llm_usage_event_in_session
from framework.billing.pricing import get_pricing_version
from framework.billing.provider_dispatch_attempt import (
    ProviderDispatchAttempt,
    prepare_provider_dispatch_finalization_in_session,
    record_provider_dispatch_unknown,
)
from framework.budget.funder_runtime import deliver_committed_outcome
from framework.context.tool_context import get_agent_id, get_agent_name, get_conversation_id
from framework.database import connection
from framework.database.connection import get_async_session, validate_tenant_name
from framework.llm.model_registry import get_canonical_model_id, get_model_provider
from framework.llm.provider_ids import BEDROCK_PROVIDER_ID
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import ExecutionContext
from framework.observability.usage_context import get_usage_principal_id, get_usage_principal_type
from framework.services.outbox_handler_names import HANDLER_RECORD_LLM_USAGE
from framework.services.outbox_service import enqueue_outbox, enqueue_outbox_in_session, schedule_outbox_apply

logger = get_logger()


_ACCOUNTING_DB_SEMAPHORES: WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    WeakValueDictionary[str, asyncio.Semaphore],
] = WeakKeyDictionary()


def _accounting_db_semaphore(tenant_id: str) -> asyncio.Semaphore:
    """Return the event-loop-local accounting admission limit for one tenant."""
    loop = asyncio.get_running_loop()
    tenant_semaphores = _ACCOUNTING_DB_SEMAPHORES.get(loop)
    if tenant_semaphores is None:
        tenant_semaphores = WeakValueDictionary()
        _ACCOUNTING_DB_SEMAPHORES[loop] = tenant_semaphores
    semaphore = tenant_semaphores.get(tenant_id)
    if semaphore is None:
        semaphore = asyncio.Semaphore(DEFAULT_LLM_ACCOUNTING_DB_CONCURRENCY)
        tenant_semaphores[tenant_id] = semaphore
    return semaphore


def require_provider_execution_accounting(*, enabled: bool, tenant_id: str | None) -> None:
    """Reject paid production dispatches that cannot own durable execution spend."""
    if not enabled:
        raise LLMUsageAccountingError("Provider execution spend accounting cannot be disabled")
    if not isinstance(tenant_id, str) or not tenant_id:
        raise LLMUsageAccountingError("Paid provider execution requires a tenant_id")

    if validate_tenant_name(tenant_id) != tenant_id or connection.get_current_tenant() not in (None, tenant_id):
        raise LLMUsageAccountingError("Provider accounting tenant differs from the active tenant context")


def resolve_usage_event_key(key: str | None) -> str:
    """Allocate missing identities once and preserve the exact key through settlement."""
    return f"llm_usage_{uuid.uuid4().hex}" if key is None else require_exact_string(key, field_name="usage_event_key")


CostAmount = Decimal | int | float


def _decimal_cost(amount: CostAmount) -> Decimal:
    if isinstance(amount, Decimal):
        return amount
    return Decimal(str(amount))


def _validate_billable_charge(
    *,
    execution_charge: ExecutionCharge | None,
    tenant_id: str | None,
    billing_scope_id: str | None,
    credential_version_id: str | None,
    total_cost_usd: float | Decimal,
    captured_snapshot: Any,
    pricing_basis: dict[str, Any] | None,
    usage_event_key: str | None,
    model: str,
    rate_card_id: str | None,
) -> dict[str, Any] | None:
    """Check a billable charge's identities, total and card provenance; return pricing_basis with breach evidence."""
    require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
    if not isinstance(execution_charge, ExecutionCharge):
        raise LLMUsageAccountingError("Billable LLM usage requires a complete ExecutionCharge")
    identities = {
        "billing_scope_id": billing_scope_id,
        "credential_version_id": credential_version_id,
    }
    missing_identities = [name for name, value in identities.items() if type(value) is not str or not value]
    if missing_identities:
        raise LLMUsageAccountingError(
            f"Billable LLM usage requires billing identities: {', '.join(missing_identities)}"
        )
    try:
        recorded_total = _decimal_cost(total_cost_usd)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("record_llm_usage payload 'total_cost_usd' must be numeric") from exc
    if execution_charge.total != recorded_total:
        raise LLMUsageAccountingError("ExecutionCharge total must equal total_cost_usd")
    if (
        captured_snapshot is not None
        and captured_snapshot.conservative
        and execution_charge.total > captured_snapshot.ceiling_usd
    ):
        overage = execution_charge.total - captured_snapshot.ceiling_usd
        pricing_basis = {
            **(pricing_basis or {}),
            "price_snapshot_ceiling_breached": True,
            "price_snapshot_ceiling_usd": canonical_decimal(captured_snapshot.ceiling_usd),
            "price_snapshot_actual_usd": canonical_decimal(execution_charge.total),
            "price_snapshot_ceiling_overage_usd": canonical_decimal(overage),
        }
        logger.error(
            "Provider execution charge exceeded its immutable pre-dispatch price ceiling; "
            "recording the exact charge with breach evidence",
            event="llm.cost_accounting.price_snapshot_ceiling_breached",
            data={
                "tenant_id": tenant_id,
                "usage_event_key": usage_event_key,
                "model": model,
                "price_snapshot_digest": captured_snapshot.digest,
                "ceiling_usd": canonical_decimal(captured_snapshot.ceiling_usd),
                "actual_usd": canonical_decimal(execution_charge.total),
                "overage_usd": canonical_decimal(overage),
            },
        )
    if execution_charge.source == "rate_card" or (
        execution_charge.source == "estimated_ceiling" and rate_card_id is not None
    ):
        if rate_card_id is None and captured_snapshot is None:
            raise LLMUsageAccountingError("Card-priced execution charges require a captured price snapshot")
        if rate_card_id is not None and rate_card_id != execution_charge.source_reference:
            raise LLMUsageAccountingError("Card-priced execution charges require the matching rate_card_id")
    elif rate_card_id is not None:
        raise LLMUsageAccountingError("Request-total execution charges cannot carry rate_card_id")
    return pricing_basis


def _canonical_usage_model(
    *,
    model: str,
    served_model_name: str | None,
    resolved_model_name: str | None,
    billing_provider: str | None,
    captured_snapshot: Any,
) -> str:
    """The billing model identity for a usage row, reconciled with the captured price snapshot."""
    canonical_model = get_canonical_model_id(served_model_name or model) or served_model_name or model
    if (
        captured_snapshot is not None
        and captured_snapshot.provider == "openrouter"
        and canonical_model == captured_snapshot.model_name.removeprefix("openrouter/")
    ):
        # OpenRouter reports the routed model without LiteLLM's provider prefix.
        # This is the same identity, not permission to accept a different model.
        canonical_model = captured_snapshot.model_name
    if captured_snapshot is not None and captured_snapshot.provider == BEDROCK_PROVIDER_ID:
        # The usage calculator returns the foundation-model pricing key, but
        # retained evidence identifies the actual dispatch profile. Keep that
        # identity only after proving both resolve to the same pricing model.
        qualified_model = canonical_model if "/" in canonical_model else f"bedrock/{canonical_model}"
        if bedrock_pricing_model_id(qualified_model) == bedrock_pricing_model_id(captured_snapshot.model_name):
            canonical_model = captured_snapshot.model_name
    if captured_snapshot is not None and captured_snapshot.operation == "decision":
        # Native decisions report a versioned served model outside the request catalog.
        # The admitted request owns the billing model; served_model_name retains the response identity.
        if resolved_model_name != captured_snapshot.model_name or billing_provider != captured_snapshot.provider:
            raise LLMUsageAccountingError("Decision usage does not match its admitted provider and model")
        canonical_model = captured_snapshot.model_name
    return canonical_model


async def record_llm_usage_event(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    reasoning_tokens: int = 0,
    input_cost_usd: float | Decimal = 0.0,
    output_cost_usd: float | Decimal = 0.0,
    cached_cost_usd: float | Decimal = 0.0,
    cache_write_cost_usd: float | Decimal = 0.0,
    total_cost_usd: float | Decimal = 0.0,
    pricing_version: str | None = None,
    pricing_basis: dict[str, Any] | None = None,
    usage_event_key: str | None = None,
    duration_ms: int | None = None,
    success: bool,
    error_type: str | None = None,
    metadata: dict[str, Any] | None = None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    event_created_at: datetime | None = None,
    execution_charge: ExecutionCharge | None = None,
    installation_id: str | None = None,
    billing_scope_id: str | None = None,
    credential_version_id: str | None = None,
    rate_card_id: str | None = None,
    billing_provider: str | None = None,
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
    served_model_name: str | None = None,
) -> bool:
    billable = execution_charge is not None
    if _is_pre_dispatch_admission_rejection(
        success=success,
        error_type=error_type,
        provider_dispatch_attempt=provider_dispatch_attempt,
        billable=billable,
        total_cost_usd=total_cost_usd,
        token_counts=(input_tokens, output_tokens, cached_tokens, cache_write_tokens, reasoning_tokens),
    ):
        # Admission failed before dispatch (retaining rejection if prepared). No provider
        # ran, so there is no usage to finalize. Enqueuing a synthetic usage row
        # would conflict with that rejection's terminal evidence digest.
        return False
    captured_snapshot = provider_dispatch_attempt.price_snapshot if provider_dispatch_attempt is not None else None
    if provider_dispatch_attempt is not None and provider_dispatch_attempt.usage_event_key != usage_event_key:
        raise LLMUsageAccountingError("Provider dispatch attempt does not match the usage event key")
    if provider_dispatch_attempt is not None and provider_dispatch_attempt.tenant_id != tenant_id:
        raise LLMUsageAccountingError("Provider dispatch attempt does not match the usage tenant")
    if (
        provider_dispatch_attempt is not None
        and isinstance(execution_charge, ExecutionCharge)
        and execution_charge.source == "estimated_ceiling"
    ):
        await record_provider_dispatch_unknown(provider_dispatch_attempt, reason="estimated_charge_not_measured")
        return False
    if success and not billable:
        require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
        raise LLMUsageAccountingError("Successful LLM usage requires a complete ExecutionCharge")
    if billable:
        pricing_basis = _validate_billable_charge(
            execution_charge=execution_charge,
            tenant_id=tenant_id,
            billing_scope_id=billing_scope_id,
            credential_version_id=credential_version_id,
            total_cost_usd=total_cost_usd,
            captured_snapshot=captured_snapshot,
            pricing_basis=pricing_basis,
            usage_event_key=usage_event_key,
            model=model,
            rate_card_id=rate_card_id,
        )
    if not tenant_id:
        return False
    conversation_id = _resolve_usage_conversation_id(context)
    if pricing_version is None:
        # No precomputed cost breakdown (failure paths, zero-token calls):
        # stamp the rate snapshot in effect when the row is written.
        pricing_version = get_pricing_version()
    canonical_model = _canonical_usage_model(
        model=model,
        served_model_name=served_model_name,
        resolved_model_name=resolved_model_name,
        billing_provider=billing_provider,
        captured_snapshot=captured_snapshot,
    )
    canonical_requested_model = _canonical_optional_model_name(requested_model_name)
    canonical_resolved_model = _canonical_optional_model_name(resolved_model_name)
    canonical_served_model = _canonical_optional_model_name(served_model_name)
    recorded_provider = billing_provider or get_model_provider(canonical_model, default="openai")
    if type(recorded_provider) is not str or not recorded_provider:
        raise LLMUsageAccountingError(f"Cannot identify billing provider for model {canonical_model!r}")
    event_metadata = _usage_event_metadata(metadata=metadata, context=context, success=success)
    captured_agent = getattr(provider_dispatch_attempt, "agent_attribution", None)
    usage_identity = _usage_identity(provider_dispatch_attempt, tenant_id)
    usage_event = LlmUsageOutboxPayload(
        usage_event_key=resolve_usage_event_key(usage_event_key),
        created_at=event_created_at
        or (
            provider_dispatch_attempt.funding.captured_at
            if provider_dispatch_attempt is not None and provider_dispatch_attempt.funding is not None
            else datetime.now(timezone.utc)
        ),
        tenant_name=tenant_id,
        **usage_identity,
        agent_id=captured_agent.agent_id if captured_agent is not None else _resolve_usage_agent_id(context),
        agent_name=captured_agent.agent_name if captured_agent is not None else _resolve_usage_agent_name(context),
        conversation_id=conversation_id,
        call_id=getattr(context, "call_id", None),
        provider=recorded_provider,
        model_name=canonical_model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        cache_write_tokens=cache_write_tokens,
        reasoning_tokens=reasoning_tokens,
        input_cost_usd=_non_negative_cost(input_cost_usd, "input_cost_usd"),
        output_cost_usd=_non_negative_cost(output_cost_usd, "output_cost_usd"),
        cached_cost_usd=_non_negative_cost(cached_cost_usd, "cached_cost_usd"),
        cache_write_cost_usd=_non_negative_cost(cache_write_cost_usd, "cache_write_cost_usd"),
        total_cost_usd=_non_negative_cost(total_cost_usd, "total_cost_usd"),
        pricing_version=pricing_version,
        pricing_basis=pricing_basis if pricing_basis is not None else {},
        duration_ms=duration_ms,
        success=success,
        error_type=error_type,
        metadata=event_metadata,
        execution_charge=execution_charge,
        installation_id=installation_id,
        billing_scope_id=billing_scope_id,
        credential_version_id=credential_version_id,
        rate_card_id=rate_card_id,
        price_snapshot=captured_snapshot,
        requested_model_name=canonical_requested_model,
        resolved_model_name=canonical_resolved_model,
        served_model_name=canonical_served_model or canonical_model,
    )
    payload = usage_event.to_payload()
    usage_recorded = await _enqueue_llm_usage_event_payload(
        tenant_id=tenant_id,
        model=model,
        payload=payload,
        provider_dispatch_attempt=provider_dispatch_attempt,
    )
    return usage_recorded


def _is_pre_dispatch_admission_rejection(
    *,
    success: bool,
    error_type: str | None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None,
    billable: bool,
    total_cost_usd: float | Decimal,
    token_counts: tuple[int, ...],
) -> bool:
    return (
        not success
        and error_type
        in {"BudgetLimitReached", "UserBudgetLimitReached", "RunBudgetReached", "BudgetEnforcementUnavailable"}
        and provider_dispatch_attempt is None
        and not billable
        and total_cost_usd == 0
        and not any(token_counts)
    )


def _usage_identity(provider_dispatch_attempt: ProviderDispatchAttempt | None, tenant_id: str) -> dict[str, Any]:
    return (
        provider_dispatch_attempt.funding.usage_identity_for_tenant(tenant_id)
        if provider_dispatch_attempt is not None and provider_dispatch_attempt.funding is not None
        else {"user_id": get_usage_principal_id(), "principal_type": get_usage_principal_type()}
    )


def _canonical_optional_model_name(model_name: str | None) -> str | None:
    return get_canonical_model_id(model_name) or model_name if model_name else None


def _usage_event_metadata(*, metadata: dict[str, Any] | None, context: Any | None, success: bool) -> dict[str, Any]:
    if metadata is not None and type(metadata) is not dict:
        raise ValueError(f"record_llm_usage payload 'metadata' must be a dict, got {type(metadata).__name__}")
    event_metadata = dict(metadata) if metadata is not None else {}
    if isinstance(context, ExecutionContext):
        # A failed request leaves the rewrite for the request that follows it.
        history_rewrite = context.take_history_rewrite() if success else context.history_rewrite
        event_metadata["history_rewrite"] = (
            {"kind": history_rewrite.kind, "removed_tokens": history_rewrite.removed_tokens}
            if history_rewrite is not None
            else {"kind": "none", "removed_tokens": 0}
        )
    return event_metadata


async def _enqueue_llm_usage_event_payload(
    *,
    tenant_id: str,
    model: str,
    payload: dict[str, Any],
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
) -> bool:
    if provider_dispatch_attempt is None and payload.get("charge_digest") is not None:
        raise LLMUsageAccountingError("Billable usage requires an enrolled provider dispatch attempt")
    try:
        if connection.get_current_tenant() not in (None, tenant_id):
            raise ValueError("Usage tenant differs from the active tenant context")
        if provider_dispatch_attempt is not None and provider_dispatch_attempt.tenant_id != tenant_id:
            raise ValueError("Provider dispatch attempt tenant does not match the usage event tenant")
        async with _accounting_db_semaphore(tenant_id), connection.tenant_context(tenant_id):
            if provider_dispatch_attempt is None:
                await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, payload)
            else:
                database = await connection.get_database()
                async with database.async_session_factory() as session:
                    changed = await prepare_provider_dispatch_finalization_in_session(
                        session,
                        provider_dispatch_attempt,
                        payload,
                    )
                    if not changed:
                        return True
                    outbox_id = None
                    try:
                        # This projection is SQL-only. Reuse the outcome transaction
                        # rather than opening three more transactions to replay it.
                        async with session.begin_nested():
                            await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(payload))
                    except Exception as exc:  # noqa: BLE001 - exact outcome and retry intent must still commit.
                        outbox_id = await enqueue_outbox_in_session(session, HANDLER_RECORD_LLM_USAGE, payload)
                        logger.warning(
                            "Usage projection deferred to durable outbox",
                            event="llm_usage.projection_deferred",
                            data={"tenant": tenant_id, "error_type": type(exc).__name__},
                        )
                    await session.commit()
                if outbox_id is not None:
                    schedule_outbox_apply(outbox_id, HANDLER_RECORD_LLM_USAGE, payload)
                # Swap the hold for the settled charge (or release it) now,
                # not on the next minute-long delivery poll.
                await deliver_committed_outcome(
                    get_async_session,
                    tenant_id=tenant_id,
                    attempt_id=uuid.UUID(provider_dispatch_attempt.attempt_id),
                )
        return True
    except Exception as exc:  # noqa: BLE001 - convert durable accounting failures into a typed runtime error
        logger.warning(
            "Failed to enqueue LLM usage event",
            event="llm_usage.enqueue_failed",
            data={"tenant": tenant_id, "model": model, "error_type": type(exc).__name__},
        )
        if payload.get("success") is True:
            raise LLMUsageAccountingError("Successful LLM usage could not be durably recorded") from exc
        return False


def _resolve_usage_conversation_id(context: Any | None) -> str | None:
    """Link an attempt and its usage row to the same conversation, the key evaluation reports read spend by."""
    conversation_id = getattr(context, "conversation_id", None)
    if conversation_id is None:
        conversation_id = get_conversation_id()
    if conversation_id is not None and (
        not isinstance(conversation_id, str) or not conversation_id or conversation_id != conversation_id.strip()
    ):
        raise ValueError("conversation_id must be a non-empty, unpadded string when provided")
    return conversation_id


def _resolve_usage_agent_id(context: Any | None = None) -> str | None:
    context_agent_id = getattr(context, "agent_id", None)
    if context_agent_id:
        return str(context_agent_id)
    context_agent_name = getattr(context, "agent_name", None)
    if isinstance(context_agent_name, str) and context_agent_name.strip():
        return None
    metadata = getattr(context, "metadata", None)
    additional_data = getattr(metadata, "additional_data", None)
    if isinstance(additional_data, dict):
        if additional_data.get("agent_id"):
            return str(additional_data["agent_id"])
        agent_name = additional_data.get("agent_name")
        if isinstance(agent_name, str) and agent_name.strip():
            return None
    return get_agent_id()


def _resolve_usage_agent_name(context: Any | None = None) -> str | None:
    context_agent_name = getattr(context, "agent_name", None)
    if isinstance(context_agent_name, str) and context_agent_name.strip():
        return context_agent_name.strip()

    metadata = getattr(context, "metadata", None)
    additional_data = getattr(metadata, "additional_data", None)
    if isinstance(additional_data, dict):
        agent_name = additional_data.get("agent_name")
        if isinstance(agent_name, str) and agent_name.strip():
            return agent_name.strip()
    # Mirrors ``_resolve_usage_agent_id`` — when the LLM call's context
    # doesn't carry the name (which is the common path for Agent.run loops
    # whose ExecutionContext has no agent_name field), fall back to the
    # contextvar Agent.run sets at turn entry so sub-agent calls attribute
    # to the right agent in the cost dashboard.
    return get_agent_name()


async def record_provider_attempt_failure(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    usage_event_key: str,
    duration_ms: int,
    error_type: str,
    operation: str,
    stream: bool = False,
    reasoning_effort: str | None = None,
    provider_started: bool = True,
    no_spend_proven: bool,
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    billing_provider: str | None = None,
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
    served_model_name: str | None = None,
) -> bool:
    """Durably retain an attempted provider call as uncertain spend."""
    if not provider_started and provider_dispatch_attempt is None:
        # Preparation/admission failed before the caller obtained an attempt.
        # There is no provider receipt to persist. Admission owns any prepared
        # attempt's rejection; a synthetic usage row would conflict with it.
        return False
    metadata = {
        "operation": operation,
        "stream": stream,
        "reasoning_effort": reasoning_effort if isinstance(reasoning_effort, str) else None,
    }
    if provider_started and not no_spend_proven:
        # The provider may have completed billable work after the connection
        # failed. Keep the durable dispatch evidence and delegated admission
        # hold until its stale-attempt lifecycle runs; booking a local estimate
        # or erasing the attempt would both misstate exact execution spend.
        if provider_dispatch_attempt is not None:
            await record_provider_dispatch_unknown(provider_dispatch_attempt, reason=error_type)
        return False
    return await record_llm_usage_event(
        tenant_id=tenant_id,
        context=context,
        model=model,
        input_tokens=0,
        output_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        usage_event_key=usage_event_key,
        duration_ms=duration_ms,
        success=False,
        error_type=error_type,
        metadata=metadata,
        provider_dispatch_attempt=provider_dispatch_attempt,
        billing_provider=billing_provider,
        requested_model_name=requested_model_name,
        resolved_model_name=resolved_model_name,
        served_model_name=served_model_name,
    )
