"""Durable ownership of budget reservations across provider dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import sqlalchemy as sa

from framework.billing.attempt_evidence import prepare_attempt_in_session, transition_attempt_in_session
from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.billing.attempt_price_snapshot import AttemptPriceSnapshot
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
_PHASE_PRE_DISPATCH = "pre_dispatch"
_PHASE_DISPATCHABLE = "dispatchable"
_CEILING_PRICING_VERSION = "budget-reservation-ceiling"


@dataclass(frozen=True)
class ProviderDispatchAttempt:
    attempt_id: str
    tenant_id: str
    usage_event_key: str
    price_snapshot: AttemptPriceSnapshot | None = None
    funding: AttemptFundingEvidence | None = None


def _decode_payload(
    payload: dict[str, Any],
) -> tuple[str, str, dict[str, Any] | None, str, dict[str, Any], AttemptPriceSnapshot | None]:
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
        "pricing_operation",
        "reservation_ceiling_usd",
    ):
        value = evidence.get(field_name)
        if value is not None:
            require_non_empty_str(value, f"dispatch_evidence.{field_name}")
    raw_snapshot = evidence.get("price_snapshot")
    snapshot = None
    if raw_snapshot is not None:
        if type(raw_snapshot) is not dict:
            raise ValueError("dispatch_evidence.price_snapshot must be an object")
        snapshot = AttemptPriceSnapshot.from_payload(raw_snapshot)
        if (
            snapshot.provider != evidence["provider"]
            or snapshot.model_name != evidence["model_name"]
            or snapshot.operation != evidence.get("pricing_operation", evidence["operation"])
        ):
            raise ValueError("dispatch_evidence.price_snapshot identity does not match the attempt")
    return tenant_id, usage_event_key, release_payload, phase, evidence, snapshot


async def arm_provider_dispatch_attempt(
    *,
    tenant_id: str | None,
    usage_event_key: str,
    budget_reservation_release: dict[str, Any] | None,
    dispatch_evidence: dict[str, Any],
    now: datetime | None = None,
    dispatchable: bool = False,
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
    *_decoded, snapshot = _decode_payload(payload)
    funding = (
        AttemptFundingEvidence.model_validate(dispatch_evidence["funding"]) if "funding" in dispatch_evidence else None
    )
    if funding is not None and funding.tenant_id != tenant_id:
        raise ValueError("Attempt funding tenant does not match dispatch tenant")

    async def _arm() -> str:
        database = await get_database()
        async with database.async_session_factory() as session:
            attempt_id = await prepare_attempt_in_session(
                session,
                tenant_id=tenant_id,
                usage_event_key=payload["usage_event_key"],
                evidence=payload,
                created_at=created_at,
                dispatchable=dispatchable,
            )
            await session.commit()
        return attempt_id

    if get_current_tenant() == tenant_id:
        attempt_id = await _arm()
    else:
        async with tenant_context(tenant_id):
            attempt_id = await _arm()
    return ProviderDispatchAttempt(
        attempt_id=attempt_id,
        tenant_id=tenant_id,
        usage_event_key=payload["usage_event_key"],
        price_snapshot=snapshot,
        funding=funding,
    )


async def mark_provider_dispatch_attempt_dispatchable(attempt: ProviderDispatchAttempt) -> None:
    """Commit the point after which the external provider may receive the request."""

    async def _mark() -> None:
        database = await get_database()
        async with database.async_session_factory() as session:
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="dispatchable",
                payload={},
            )
            await session.commit()

    if get_current_tenant() == attempt.tenant_id:
        await _mark()
    else:
        async with tenant_context(attempt.tenant_id):
            await _mark()


async def cancel_provider_dispatch_attempt(attempt: ProviderDispatchAttempt, *, any_phase: bool = False) -> None:
    """Retain a proven no-spend cancellation; never erase dispatched evidence."""

    async def _cancel() -> None:
        database = await get_database()
        async with database.async_session_factory() as session:
            if not any_phase:
                phase = (
                    await session.execute(
                        sa.text("SELECT phase FROM provider_attempt_evidence WHERE attempt_id = :id FOR UPDATE"),
                        {"id": attempt.attempt_id},
                    )
                ).scalar_one()
                if phase not in {_PHASE_PRE_DISPATCH, "rejected"}:
                    raise ValueError("Cannot cancel a potentially dispatched attempt without no-spend proof")
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": "provider_rejected" if any_phase else "cancelled_before_dispatch"},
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
    payload: dict[str, Any],
) -> bool:
    event = LlmUsageOutboxPayload.decode(payload)
    if event.tenant_name != attempt.tenant_id or event.usage_event_key != attempt.usage_event_key:
        raise ValueError("Attempt outcome identity mismatch")
    return await transition_attempt_in_session(
        session,
        attempt_id=attempt.attempt_id,
        tenant_id=attempt.tenant_id,
        usage_event_key=attempt.usage_event_key,
        phase="settled" if event.execution_charge is not None else "rejected",
        payload=payload,
    )


async def record_provider_dispatch_unknown(attempt: ProviderDispatchAttempt, *, reason: str) -> None:
    """Keep uncertain exposure durable, without manufacturing a usage charge."""
    async with tenant_context(attempt.tenant_id):
        database = await get_database()
        async with database.async_session_factory() as session:
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="unknown",
                payload={"reason": reason},
            )
            await session.commit()


def _stale_dispatch_ceiling_event(
    *,
    tenant_id: str,
    usage_event_key: str,
    evidence: dict[str, Any],
    snapshot: AttemptPriceSnapshot | None,
) -> LlmUsageOutboxPayload | None:
    """Bound a dispatch that outlived its process by its captured price ceiling.

    The request reached the provider and may well have been billed, but no
    outcome ever came back, so no token count exists to price. The immutable
    pre-dispatch snapshot is the durable upper bound on what that request could
    have cost. During the rollout, older attempts can still carry only their
    reservation ceiling. Returns ``None`` when neither captured bound exists;
    resolving today's repository pricing would rewrite history.
    """
    raw_ceiling = evidence.get("reservation_ceiling_usd")
    if snapshot is not None:
        amount = snapshot.ceiling_usd
        pricing_version = snapshot.source_version
        pricing_source = "attempt_price_snapshot"
        cost_source = "captured_ceiling"
        reference = f"attempt_price_snapshot:{snapshot.digest}"
    elif raw_ceiling is not None:
        # Rollout compatibility for attempts armed before snapshots were
        # deployed. New snapshot-bearing attempts never consult this value.
        try:
            amount = Decimal(raw_ceiling)
        except InvalidOperation as exc:
            raise ValueError("dispatch_evidence.reservation_ceiling_usd must be an exact decimal string") from exc
        pricing_source = "budget_reservation_ceiling"
        cost_source = "reservation_basis"
        reference = f"budget_reservation:{usage_event_key}"
        pricing_version = _CEILING_PRICING_VERSION
    else:
        return None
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
        pricing_version=pricing_version,
        pricing_basis={
            "pricing_source": pricing_source,
            "cost_source": cost_source,
            "operation": evidence["operation"],
            # This is a request-total upper bound, not a per-meter allocation.
            # The full captured card remains attached as immutable evidence,
            # but claiming its id as the charge source would falsely imply
            # that the ceiling line itself was calculated from a card meter.
            "rate_card_id": evidence.get("rate_card_id") if snapshot is None else None,
            "provider_request_id": evidence.get("provider_request_id"),
            "request_digest": evidence["request_digest"],
        },
        duration_ms=None,
        success=False,
        error_type=STALE_DISPATCH_ERROR_TYPE,
        metadata={"operation": evidence["operation"], "provider_dispatch_phase": _PHASE_DISPATCHABLE},
        execution_charge=request_ceiling_charge(
            amount=amount,
            reference=reference,
            dimensions={
                "provider": evidence["provider"],
                "model_name": evidence["model_name"],
                "operation": evidence["operation"],
            },
        ),
        installation_id=evidence["installation_id"],
        billing_scope_id=evidence["billing_scope_id"],
        credential_version_id=evidence["credential_version_id"],
        price_snapshot=snapshot,
        operation_name=evidence["operation"],
        requested_model_name=evidence.get("requested_model_name"),
        resolved_model_name=evidence.get("resolved_model_name"),
        served_model_name=evidence.get("served_model_name"),
    )


async def release_stale_provider_dispatch_attempt(payload: dict[str, Any], *, session: Any) -> None:
    """Release pre-dispatch holds; settle post-dispatch evidence as a ceiling."""
    from framework.services.outbox_handlers import HANDLER_RECORD_LLM_USAGE

    tenant_id, usage_event_key, release_payload, phase, evidence, snapshot = _decode_payload(payload)
    if get_current_tenant() != tenant_id:
        raise ValueError("Provider dispatch attempt does not belong to the active tenant")
    if phase == _PHASE_DISPATCHABLE:
        ceiling_event = _stale_dispatch_ceiling_event(
            tenant_id=tenant_id,
            usage_event_key=usage_event_key,
            evidence=evidence,
            snapshot=snapshot,
        )
        if ceiling_event is None:
            raise TerminalOutboxError(
                f"Provider dispatch {usage_event_key!r} outlived its process with neither a price snapshot "
                f"nor reserved capacity available to bound its spend: {evidence!r}"
            )
        logger.error(
            f"Provider dispatch {usage_event_key!r} never reported an outcome; recording its captured price ceiling",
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
    "record_provider_dispatch_unknown",
    "release_stale_provider_dispatch_attempt",
]
