"""Durable ownership of budget reservations across provider dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import sqlalchemy as sa

from framework.billing.execution_charges import request_ceiling_charge
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.database.connection import get_current_tenant, get_database, tenant_context
from framework.logging.enhanced_logger import get_logger
from framework.services.outbox_service import TerminalOutboxError, enqueue_outbox_in_session
from framework.utils.validation import require_non_empty_str

logger = get_logger()

HANDLER_PROVIDER_DISPATCH_ATTEMPT = "provider_dispatch_attempt"
HANDLER_RELEASE_LLM_BUDGET_RESERVATIONS = "release_llm_budget_reservations"
PROVIDER_DISPATCH_ATTEMPT_SCHEMA = "provider-dispatch-attempt/v2"
STALE_DISPATCH_ERROR_TYPE = "ProviderDispatchAttemptStale"
_STALE_AFTER = timedelta(hours=24)
_PHASE_PRE_DISPATCH = "pre_dispatch"
_PHASE_DISPATCHABLE = "dispatchable"
_CEILING_PRICING_VERSION = "budget-reservation-ceiling"


@dataclass(frozen=True)
class ProviderDispatchAttempt:
    outbox_id: str
    tenant_id: str


def _decode_payload(payload: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None, str, dict[str, Any]]:
    schema_version = payload.get("schema_version")
    if schema_version != PROVIDER_DISPATCH_ATTEMPT_SCHEMA:
        raise ValueError("Provider dispatch attempt schema_version is invalid")
    tenant_id = require_non_empty_str(payload.get("tenant_id"), "tenant_id")
    usage_event_key = require_non_empty_str(payload.get("usage_event_key"), "usage_event_key")
    release_payload = payload.get("budget_reservation_release")
    if release_payload is not None and not isinstance(release_payload, dict):
        raise ValueError("Provider dispatch budget_reservation_release must be an object")
    phase = payload.get("phase")
    if phase not in {_PHASE_PRE_DISPATCH, _PHASE_DISPATCHABLE}:
        raise ValueError("Provider dispatch attempt phase is invalid")
    evidence = payload.get("dispatch_evidence")
    if not isinstance(evidence, dict):
        raise ValueError("Provider dispatch attempt dispatch_evidence must be an object")
    for field_name in (
        "provider",
        "model_name",
        "operation",
        "installation_id",
        "billing_scope_id",
        "credential_version_id",
        "principal_type",
        "request_digest",
    ):
        require_non_empty_str(evidence.get(field_name), f"dispatch_evidence.{field_name}")
    for field_name in (
        "requested_model_name",
        "resolved_model_name",
        "served_model_name",
        "provider_request_id",
        "rate_card_id",
        "reservation_ceiling_usd",
    ):
        value = evidence.get(field_name)
        if value is not None:
            require_non_empty_str(value, f"dispatch_evidence.{field_name}")
    return tenant_id, usage_event_key, release_payload, phase, evidence


async def arm_provider_dispatch_attempt(
    *,
    tenant_id: str | None,
    usage_event_key: str,
    budget_reservation_release: dict[str, Any] | None,
    dispatch_evidence: dict[str, Any],
    now: datetime | None = None,
) -> ProviderDispatchAttempt | None:
    """Commit reservation ownership before the provider can receive a request."""
    if tenant_id is None:
        return None
    created_at = now or datetime.now(timezone.utc)
    if created_at.tzinfo is None:
        raise ValueError("Provider dispatch attempt time must be timezone-aware")
    payload = {
        "schema_version": PROVIDER_DISPATCH_ATTEMPT_SCHEMA,
        "phase": _PHASE_PRE_DISPATCH,
        "tenant_id": tenant_id,
        "usage_event_key": require_non_empty_str(usage_event_key, "usage_event_key"),
        "budget_reservation_release": budget_reservation_release,
        "dispatch_evidence": dict(dispatch_evidence),
    }
    _decode_payload(payload)

    async def _arm() -> str:
        database = await get_database()
        async with database.async_session_factory() as session:
            outbox_id = await enqueue_outbox_in_session(session, HANDLER_PROVIDER_DISPATCH_ATTEMPT, payload)
            await session.execute(
                sa.text("UPDATE persistence_outbox SET next_retry_at = :stale_at WHERE id = :id"),
                {"id": outbox_id, "stale_at": created_at.astimezone(timezone.utc) + _STALE_AFTER},
            )
            await session.commit()
        return outbox_id

    if get_current_tenant() == tenant_id:
        outbox_id = await _arm()
    else:
        async with tenant_context(tenant_id):
            outbox_id = await _arm()
    return ProviderDispatchAttempt(outbox_id=outbox_id, tenant_id=tenant_id)


async def mark_provider_dispatch_attempt_dispatchable(attempt: ProviderDispatchAttempt) -> None:
    """Commit the point after which the external provider may receive the request."""

    async def _mark() -> None:
        database = await get_database()
        async with database.async_session_factory() as session:
            row = await session.execute(
                sa.text(
                    """
                    UPDATE persistence_outbox
                    SET payload = jsonb_set(
                        jsonb_set(payload, '{phase}', CAST(:phase AS jsonb), false),
                        '{dispatched_at}',
                        to_jsonb(now()::text),
                        true
                    )
                    WHERE id = :id
                      AND handler = :handler
                      AND payload->>'phase' = :expected_phase
                    RETURNING id
                    """
                ),
                {
                    "id": attempt.outbox_id,
                    "handler": HANDLER_PROVIDER_DISPATCH_ATTEMPT,
                    "phase": '"dispatchable"',
                    "expected_phase": _PHASE_PRE_DISPATCH,
                },
            )
            if row.scalar_one_or_none() is None:
                raise RuntimeError("Provider dispatch attempt could not become dispatchable")
            await session.commit()

    if get_current_tenant() == attempt.tenant_id:
        await _mark()
    else:
        async with tenant_context(attempt.tenant_id):
            await _mark()


async def cancel_provider_dispatch_attempt(attempt: ProviderDispatchAttempt, *, any_phase: bool = False) -> None:
    """Remove a dispatch intent; ambiguous outcomes are not recorded as spend."""

    async def _cancel() -> None:
        database = await get_database()
        async with database.async_session_factory() as session:
            phase_clause = "" if any_phase else " AND payload->>'phase' = :phase"
            await session.execute(
                sa.text("DELETE FROM persistence_outbox WHERE id = :id AND handler = :handler" + phase_clause),
                {
                    "id": attempt.outbox_id,
                    "handler": HANDLER_PROVIDER_DISPATCH_ATTEMPT,
                    "phase": _PHASE_PRE_DISPATCH,
                },
            )
            await session.commit()

    if get_current_tenant() == attempt.tenant_id:
        await _cancel()
    else:
        async with tenant_context(attempt.tenant_id):
            await _cancel()


async def prepare_provider_dispatch_finalization_in_session(
    session: Any,
    attempt: ProviderDispatchAttempt,
) -> None:
    await session.execute(
        sa.text("DELETE FROM persistence_outbox WHERE id = :id AND handler = :handler"),
        {"id": attempt.outbox_id, "handler": HANDLER_PROVIDER_DISPATCH_ATTEMPT},
    )


def _stale_dispatch_ceiling_event(
    *,
    tenant_id: str,
    usage_event_key: str,
    evidence: dict[str, Any],
) -> LlmUsageOutboxPayload | None:
    """Bound a dispatch that outlived its process by the capacity it reserved.

    The request reached the provider and may well have been billed, but no
    outcome ever came back, so no token count exists to price. The reservation
    it held is the one durable upper bound on what that request could have
    cost. Returns ``None`` when the attempt carried no reservation, because
    then nothing bounds the spend and inventing a number would be worse than
    leaving the evidence parked for an operator.
    """
    raw_ceiling = evidence.get("reservation_ceiling_usd")
    if raw_ceiling is None:
        return None
    try:
        amount = Decimal(raw_ceiling)
    except InvalidOperation as exc:
        raise ValueError("dispatch_evidence.reservation_ceiling_usd must be an exact decimal string") from exc
    return LlmUsageOutboxPayload(
        usage_event_key=usage_event_key,
        created_at=datetime.now(timezone.utc),
        tenant_name=tenant_id,
        user_id=None,
        principal_type=evidence["principal_type"],
        agent_id=None,
        agent_name=None,
        conversation_id=None,
        call_id=None,
        provider=evidence["provider"],
        model_name=evidence["model_name"],
        input_tokens=0,
        output_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        input_cost_usd=Decimal(0),
        output_cost_usd=Decimal(0),
        cached_cost_usd=Decimal(0),
        cache_write_cost_usd=Decimal(0),
        total_cost_usd=amount,
        pricing_version=_CEILING_PRICING_VERSION,
        pricing_basis={
            "pricing_source": "budget_reservation_ceiling",
            "cost_source": "reservation_basis",
            "operation": evidence["operation"],
            "rate_card_id": evidence.get("rate_card_id"),
            "provider_request_id": evidence.get("provider_request_id"),
            "request_digest": evidence["request_digest"],
        },
        duration_ms=None,
        success=False,
        error_type=STALE_DISPATCH_ERROR_TYPE,
        metadata={"operation": evidence["operation"], "provider_dispatch_phase": _PHASE_DISPATCHABLE},
        execution_charge=request_ceiling_charge(
            amount=amount,
            reference=f"budget_reservation:{usage_event_key}",
            dimensions={
                "provider": evidence["provider"],
                "model_name": evidence["model_name"],
                "operation": evidence["operation"],
            },
        ),
        installation_id=evidence["installation_id"],
        billing_scope_id=evidence["billing_scope_id"],
        credential_version_id=evidence["credential_version_id"],
        requested_model_name=evidence.get("requested_model_name"),
        resolved_model_name=evidence.get("resolved_model_name"),
        served_model_name=evidence.get("served_model_name"),
    )


async def release_stale_provider_dispatch_attempt(payload: dict[str, Any], *, session: Any) -> None:
    """Release pre-dispatch holds; settle post-dispatch evidence as a ceiling."""
    from framework.services.outbox_handlers import HANDLER_RECORD_LLM_USAGE

    tenant_id, usage_event_key, release_payload, phase, evidence = _decode_payload(payload)
    if get_current_tenant() != tenant_id:
        raise ValueError("Provider dispatch attempt does not belong to the active tenant")
    if phase == _PHASE_DISPATCHABLE:
        ceiling_event = _stale_dispatch_ceiling_event(
            tenant_id=tenant_id,
            usage_event_key=usage_event_key,
            evidence=evidence,
        )
        if ceiling_event is None:
            raise TerminalOutboxError(
                f"Provider dispatch {usage_event_key!r} outlived its process with no reserved capacity "
                f"to bound its spend: {evidence!r}"
            )
        logger.error(
            f"Provider dispatch {usage_event_key!r} never reported an outcome; "
            f"recording its reserved capacity as an estimated ceiling",
            event="llm.provider_dispatch.stale_ceiling_recorded",
            data={
                "tenant_id": tenant_id,
                "usage_event_key": usage_event_key,
                "provider": evidence["provider"],
                "model_name": evidence["model_name"],
                "operation": evidence["operation"],
                "provider_request_id": evidence.get("provider_request_id"),
                "ceiling_usd": str(ceiling_event.total_cost_usd),
            },
        )
        # Idempotent on usage_event_key: if the original turn did settle and
        # simply lost the race, the durable event already there wins.
        await enqueue_outbox_in_session(session, HANDLER_RECORD_LLM_USAGE, ceiling_event.to_payload())
    if release_payload is not None:
        await enqueue_outbox_in_session(
            session,
            HANDLER_RELEASE_LLM_BUDGET_RESERVATIONS,
            release_payload,
        )


__all__ = [
    "HANDLER_PROVIDER_DISPATCH_ATTEMPT",
    "PROVIDER_DISPATCH_ATTEMPT_SCHEMA",
    "STALE_DISPATCH_ERROR_TYPE",
    "ProviderDispatchAttempt",
    "arm_provider_dispatch_attempt",
    "cancel_provider_dispatch_attempt",
    "mark_provider_dispatch_attempt_dispatchable",
    "prepare_provider_dispatch_finalization_in_session",
    "release_stale_provider_dispatch_attempt",
]
