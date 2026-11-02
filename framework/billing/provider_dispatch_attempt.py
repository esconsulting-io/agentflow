"""Durable ownership of budget reservations across provider dispatch."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
import uuid

import sqlalchemy as sa

from framework.billing.attempt_evidence import prepare_attempt_in_session, transition_attempt_in_session
from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.billing.attempt_price_snapshot import AttemptPriceSnapshot
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.database.connection import get_current_tenant, get_database, tenant_context, validate_tenant_name
from framework.services.outbox_service import TerminalOutboxError, enqueue_outbox_in_session
from framework.utils.validation import require_non_empty_str

HANDLER_PROVIDER_DISPATCH_ATTEMPT = "provider_dispatch_attempt"
HANDLER_RELEASE_LLM_BUDGET_RESERVATIONS = "release_llm_budget_reservations"
PROVIDER_DISPATCH_ATTEMPT_SCHEMA = "provider-dispatch-attempt/v2"
STALE_DISPATCH_ERROR_TYPE = "ProviderDispatchAttemptStale"
_PHASE_PRE_DISPATCH = "pre_dispatch"
_PHASE_DISPATCHABLE = "dispatchable"


@dataclass(frozen=True)
class ProviderDispatchAttempt:
    attempt_id: str
    tenant_id: str
    usage_event_key: str
    price_snapshot: AttemptPriceSnapshot | None = None
    funding: AttemptFundingEvidence | None = None
    # Learned only after dispatch; kept with an unknown outcome so reconciliation
    # can ask the provider for this generation's exact charge.
    provider_generation_id: str | None = field(default=None, compare=False)

    def observe_provider_generation(self, generation_id: str) -> None:
        object.__setattr__(self, "provider_generation_id", require_non_empty_str(generation_id, "generation_id"))


_observed_attempts: ContextVar[list[ProviderDispatchAttempt] | None] = ContextVar(
    "observed_provider_dispatch_attempts", default=None
)


@contextmanager
def observe_provider_dispatch_attempts() -> Iterator[list[ProviderDispatchAttempt]]:
    """Collect every attempt armed in this context, including tasks it starts.

    Arming is the only way to a provider, so an empty list proves nothing was sent.
    """
    observed: list[ProviderDispatchAttempt] = []
    token = _observed_attempts.set(observed)
    try:
        yield observed
    finally:
        _observed_attempts.reset(token)


async def provider_charge_outstanding(attempts: Sequence[ProviderDispatchAttempt]) -> bool:
    """Whether any attempt may have reached its provider without a settled or rejected outcome."""
    for tenant_id in {attempt.tenant_id for attempt in attempts}:
        async with tenant_context(tenant_id):
            database = await get_database()
            async with database.async_session_factory() as session:
                if await session.scalar(
                    sa.text(
                        "SELECT EXISTS (SELECT 1 FROM provider_attempt_evidence WHERE tenant_name = :tenant "
                        "AND attempt_id = ANY(:ids) AND phase IN ('dispatchable', 'unknown'))"
                    ),
                    {
                        "tenant": tenant_id,
                        "ids": [uuid.UUID(a.attempt_id) for a in attempts if a.tenant_id == tenant_id],
                    },
                ):
                    return True
    return False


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
        "billing_scope_id",
        "credential_version_id",
        "principal_type",
        "request_digest",
    ):
        require_non_empty_str(evidence.get(field_name), f"dispatch_evidence.{field_name}")
    for field_name in (
        "installation_id",
        "requested_model_name",
        "resolved_model_name",
        "served_model_name",
        "provider_request_id",
        "conversation_id",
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
    if not isinstance(tenant_id, str) or not tenant_id:
        raise ValueError("Provider dispatch requires an explicit tenant")
    if validate_tenant_name(tenant_id) != tenant_id or get_current_tenant() not in (None, tenant_id):
        raise ValueError("Provider dispatch tenant differs from the active tenant context")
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
    attempt = ProviderDispatchAttempt(
        attempt_id=attempt_id,
        tenant_id=tenant_id,
        usage_event_key=payload["usage_event_key"],
        price_snapshot=snapshot,
        funding=funding,
    )
    observed = _observed_attempts.get()
    if observed is not None:
        observed.append(attempt)
    return attempt


async def load_provider_dispatch_attempt(
    *, tenant_id: str, attempt_id: str, usage_event_key: str
) -> ProviderDispatchAttempt:
    """Rebuild an attempt armed by an earlier process from its immutable evidence.

    Work that outlives the dispatching process (a native provider batch is
    polled for hours) settles against the captured snapshot and funding, never
    against prices or attribution resolved at settlement time.
    """
    if get_current_tenant() not in (None, tenant_id):
        raise ValueError("Provider dispatch tenant differs from the active tenant context")
    async with tenant_context(tenant_id):
        database = await get_database()
        async with database.async_session_factory() as session:
            evidence = (
                await session.execute(
                    sa.text(
                        "SELECT evidence FROM provider_attempt_evidence "
                        "WHERE attempt_id = :id AND tenant_name = :tenant AND usage_event_key = :key"
                    ),
                    {"id": uuid.UUID(attempt_id), "tenant": tenant_id, "key": usage_event_key},
                )
            ).scalar_one_or_none()
    if evidence is None:
        raise ValueError("Provider dispatch attempt has no durable evidence")
    _, _, _, _, dispatch_evidence, snapshot = _decode_payload(evidence)
    return ProviderDispatchAttempt(
        attempt_id=attempt_id,
        tenant_id=tenant_id,
        usage_event_key=usage_event_key,
        price_snapshot=snapshot,
        funding=AttemptFundingEvidence.model_validate(dispatch_evidence["funding"]),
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

    if get_current_tenant() not in (None, attempt.tenant_id):
        raise ValueError("Provider dispatch tenant differs from the active tenant context")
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

    if get_current_tenant() not in (None, attempt.tenant_id):
        raise ValueError("Provider dispatch tenant differs from the active tenant context")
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
    payload = {"reason": reason}
    if attempt.provider_generation_id is not None:
        payload["provider_generation_id"] = attempt.provider_generation_id
    async with tenant_context(attempt.tenant_id):
        database = await get_database()
        async with database.async_session_factory() as session:
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="unknown",
                payload=payload,
            )
            await session.commit()


async def release_stale_provider_dispatch_attempt(payload: dict[str, Any], *, session: Any) -> None:
    """Park legacy ambiguous dispatches; a queue timestamp is not spend evidence.

    A stale pre-dispatch payload can also belong to an already dispatched attempt.
    Only the locked durable terminal phase authorizes a legacy reservation release.
    New enrolled attempts settle/release through the funder delivery lane instead.
    """
    tenant_id, usage_event_key, release_payload, _, _, _ = _decode_payload(payload)
    if get_current_tenant() != tenant_id:
        raise ValueError("Provider dispatch attempt does not belong to the active tenant")
    row = (
        (
            await session.execute(
                sa.text("""
                SELECT p.phase, EXISTS(SELECT 1 FROM funder_attempt_bindings b
                    WHERE b.attempt_id=p.attempt_id) AS enrolled
                FROM provider_attempt_evidence p
                WHERE p.tenant_name=:tenant AND p.usage_event_key=:key FOR UPDATE OF p
            """),
                {"tenant": tenant_id, "key": usage_event_key},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or row["phase"] not in {"settled", "rejected"}:
        raise TerminalOutboxError("Legacy dispatch requires a durable terminal outcome; uncertain exposure retained")
    if not row["enrolled"] and release_payload is not None:
        await enqueue_outbox_in_session(session, HANDLER_RELEASE_LLM_BUDGET_RESERVATIONS, release_payload)


__all__ = [
    "HANDLER_PROVIDER_DISPATCH_ATTEMPT",
    "PROVIDER_DISPATCH_ATTEMPT_SCHEMA",
    "STALE_DISPATCH_ERROR_TYPE",
    "ProviderDispatchAttempt",
    "arm_provider_dispatch_attempt",
    "cancel_provider_dispatch_attempt",
    "load_provider_dispatch_attempt",
    "mark_provider_dispatch_attempt_dispatchable",
    "observe_provider_dispatch_attempts",
    "provider_charge_outstanding",
    "prepare_provider_dispatch_finalization_in_session",
    "record_provider_dispatch_unknown",
    "release_stale_provider_dispatch_attempt",
]
