"""Durable evidence of provider dispatch attempts and their admission phase."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, TypedDict
import uuid

import sqlalchemy as sa

from agentflow_core.budget.attempt_evidence import prepare_attempt_in_session, transition_attempt_in_session
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.database.connection import get_current_tenant, get_database, tenant_context, validate_tenant_name
from agentflow_core.database.outbox_contract import TerminalOutboxError
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceSnapshot
from agentflow_core.usage_contracts.execution_charges import require_exact_string
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.validation import require_trimmed_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

HANDLER_PROVIDER_DISPATCH_ATTEMPT = "provider_dispatch_attempt"
PROVIDER_DISPATCH_ATTEMPT_SCHEMA = "provider-dispatch-attempt/v2"
STALE_DISPATCH_ERROR_TYPE = "ProviderDispatchAttemptStale"
_PHASE_PRE_DISPATCH = "pre_dispatch"
_PHASE_DISPATCHABLE = "dispatchable"


class IncompleteProviderUsage(TypedDict):
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    source: Literal["provider", "local_estimate"]


@dataclass(frozen=True)
class AgentUsageAttribution:
    agent_id: str | None
    agent_name: str | None

    @classmethod
    def from_evidence(cls, evidence: dict[str, Any]) -> AgentUsageAttribution | None:
        # Existing attempts predate dispatch-time attribution; absence is distinct from explicit nulls.
        if "agent_attribution" not in evidence:
            return None
        value = evidence["agent_attribution"]
        if not isinstance(value, dict) or set(value) != {"agent_id", "agent_name"}:
            raise ValueError("Dispatch agent attribution must contain agent_id and agent_name")
        for key in ("agent_id", "agent_name"):
            if value[key] is not None:
                require_trimmed_str(value[key], f"agent_attribution.{key}")
        return cls(agent_id=value["agent_id"], agent_name=value["agent_name"])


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
    agent_attribution: AgentUsageAttribution | None = None

    def observe_provider_generation(self, generation_id: str) -> None:
        object.__setattr__(self, "provider_generation_id", require_trimmed_str(generation_id, "generation_id"))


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


def _dispatch_tenant(tenant_id: str):
    if validate_tenant_name(tenant_id) != tenant_id or get_current_tenant() not in (None, tenant_id):
        raise ValueError("Provider dispatch tenant differs from the active tenant context")
    return tenant_context(tenant_id)


async def provider_charge_outstanding(attempts: Sequence[ProviderDispatchAttempt]) -> bool:
    """Whether any attempt may have reached its provider without a settled or rejected outcome."""
    attempt_ids: dict[str, list[uuid.UUID]] = {}
    for attempt in attempts:
        attempt_ids.setdefault(attempt.tenant_id, []).append(uuid.UUID(attempt.attempt_id))
    for tenant_id, ids in attempt_ids.items():
        async with _dispatch_tenant(tenant_id):
            database = await get_database()
            # One read per tenant database, so it cannot join a caller's session.
            async with session_scope(database, None) as session:
                if await session.scalar(
                    sa.text(
                        "SELECT EXISTS (SELECT 1 FROM provider_attempt_evidence WHERE tenant_name = :tenant "
                        "AND attempt_id = ANY(:ids) AND phase IN ('dispatchable', 'unknown'))"
                    ),
                    {
                        "tenant": tenant_id,
                        "ids": ids,
                    },
                ):
                    return True
    return False


def _decode_payload(
    payload: dict[str, Any],
) -> tuple[str, str, str, dict[str, Any], AttemptPriceSnapshot | None]:
    schema_version = payload.get("schema_version")
    if schema_version != PROVIDER_DISPATCH_ATTEMPT_SCHEMA:
        raise ValueError("Provider dispatch attempt schema_version is invalid")
    tenant_id = require_trimmed_str(payload.get("tenant_id"), "tenant_id")
    usage_event_key = require_exact_string(payload.get("usage_event_key"), field_name="usage_event_key")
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
        require_trimmed_str(evidence.get(field_name), f"dispatch_evidence.{field_name}")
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
            require_trimmed_str(value, f"dispatch_evidence.{field_name}")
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
    AgentUsageAttribution.from_evidence(evidence)
    return tenant_id, usage_event_key, phase, evidence, snapshot


async def prepare_provider_dispatch_attempt_in_session(
    session: Any,
    *,
    tenant_id: str | None,
    usage_event_key: str,
    dispatch_evidence: dict[str, Any],
    now: datetime | None = None,
) -> tuple[ProviderDispatchAttempt, sa.RowMapping]:
    """Insert validated evidence in the caller's tenant transaction; never commit or observe it here."""
    if not isinstance(tenant_id, str) or not tenant_id:
        raise ValueError("Provider dispatch requires an explicit tenant")
    if validate_tenant_name(tenant_id) != tenant_id or get_current_tenant() != tenant_id:
        raise ValueError("Provider dispatch tenant differs from the active tenant context")
    created_at = now or datetime.now(timezone.utc)
    if created_at.tzinfo is None:
        raise ValueError("Provider dispatch attempt time must be timezone-aware")
    payload = {
        "schema_version": PROVIDER_DISPATCH_ATTEMPT_SCHEMA,
        "phase": _PHASE_PRE_DISPATCH,
        "tenant_id": tenant_id,
        "usage_event_key": require_exact_string(usage_event_key, field_name="usage_event_key"),
        "dispatch_evidence": dict(dispatch_evidence),
    }
    *_decoded, snapshot = _decode_payload(payload)
    funding = AttemptFundingEvidence.model_validate(dispatch_evidence.get("funding"))
    if funding.tenant_id != tenant_id:
        raise ValueError("Attempt funding tenant does not match dispatch tenant")

    row = await prepare_attempt_in_session(
        session,
        tenant_id=tenant_id,
        usage_event_key=payload["usage_event_key"],
        evidence=payload,
        created_at=created_at,
    )
    attempt = ProviderDispatchAttempt(
        attempt_id=str(row["attempt_id"]),
        tenant_id=tenant_id,
        usage_event_key=payload["usage_event_key"],
        price_snapshot=snapshot,
        funding=funding,
        agent_attribution=AgentUsageAttribution.from_evidence(dispatch_evidence),
    )
    return attempt, row


def observe_prepared_provider_dispatch_attempt(attempt: ProviderDispatchAttempt) -> None:
    """Register only committed attempts with the active dispatch observer."""
    observed = _observed_attempts.get()
    if observed is not None:
        observed.append(attempt)


async def arm_provider_dispatch_attempt(
    *,
    tenant_id: str | None,
    usage_event_key: str,
    dispatch_evidence: dict[str, Any],
    now: datetime | None = None,
) -> ProviderDispatchAttempt:
    """Commit the attempt's durable evidence before the provider can receive a request."""
    if not isinstance(tenant_id, str) or not tenant_id:
        raise ValueError("Provider dispatch requires an explicit tenant")
    async with _dispatch_tenant(tenant_id):
        database = await get_database()
        # Boundary: the evidence commits before the provider can receive a request.
        async with write_scope(database, None) as session:
            attempt, _ = await prepare_provider_dispatch_attempt_in_session(
                session,
                tenant_id=tenant_id,
                usage_event_key=usage_event_key,
                dispatch_evidence=dispatch_evidence,
                now=now,
            )
    observe_prepared_provider_dispatch_attempt(attempt)
    return attempt


async def load_provider_dispatch_attempt(
    *, tenant_id: str, attempt_id: str, usage_event_key: str, session: AsyncSession | None = None
) -> ProviderDispatchAttempt:
    """Rebuild an attempt armed by an earlier process from its immutable evidence.

    Work that outlives the dispatching process (a native provider batch is
    polled for hours) settles against the captured snapshot and funding, never
    against prices or attribution resolved at settlement time.
    """
    async with _dispatch_tenant(tenant_id):
        database = await get_database()
        async with session_scope(database, session) as scoped:
            evidence = (
                await scoped.execute(
                    sa.text(
                        "SELECT evidence FROM provider_attempt_evidence "
                        "WHERE attempt_id = :id AND tenant_name = :tenant AND usage_event_key = :key"
                    ),
                    {"id": uuid.UUID(attempt_id), "tenant": tenant_id, "key": usage_event_key},
                )
            ).scalar_one_or_none()
    if evidence is None:
        raise ValueError("Provider dispatch attempt has no durable evidence")
    _, _, _, dispatch_evidence, snapshot = _decode_payload(evidence)
    return ProviderDispatchAttempt(
        attempt_id=attempt_id,
        tenant_id=tenant_id,
        usage_event_key=usage_event_key,
        price_snapshot=snapshot,
        funding=AttemptFundingEvidence.model_validate(dispatch_evidence["funding"]),
        agent_attribution=AgentUsageAttribution.from_evidence(dispatch_evidence),
    )


async def cancel_provider_dispatch_attempt(attempt: ProviderDispatchAttempt, *, any_phase: bool = False) -> None:
    """Retain a proven no-spend cancellation; never erase dispatched evidence."""

    async with _dispatch_tenant(attempt.tenant_id):
        database = await get_database()
        # Boundary: the no-spend outcome is durable once this returns.
        async with write_scope(database, None) as session:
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


async def record_provider_dispatch_unknown(
    attempt: ProviderDispatchAttempt, *, reason: str, incomplete_usage: IncompleteProviderUsage | None = None
) -> None:
    """Keep uncertain exposure durable, without manufacturing a usage charge."""
    payload: dict[str, Any] = {"reason": reason}
    if incomplete_usage is not None:
        counters = {"input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens", "reasoning_tokens"}
        if set(incomplete_usage) != counters | {"source"}:
            raise ValueError("Incomplete provider usage has invalid fields")
        if any(type(incomplete_usage[key]) is not int or incomplete_usage[key] < 0 for key in counters):
            raise ValueError("Incomplete provider usage counters must be nonnegative integers")
        if incomplete_usage["source"] not in {"provider", "local_estimate"}:
            raise ValueError("Incomplete provider usage has an invalid source")
        payload["observed_usage"] = {**incomplete_usage, "complete": False}
    if attempt.provider_generation_id is not None:
        payload["provider_generation_id"] = attempt.provider_generation_id
    async with _dispatch_tenant(attempt.tenant_id):
        database = await get_database()
        # Boundary: uncertain exposure is durable once this returns.
        async with write_scope(database, None) as session:
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="unknown",
                payload=payload,
            )


async def drain_stale_provider_dispatch_attempt(payload: dict[str, Any], *, session: Any) -> None:
    """Complete a legacy dispatch row only once its attempt reached a durable terminal phase.

    A stale pre-dispatch payload can also belong to an already dispatched
    attempt, and a queue timestamp is not spend evidence, so a row whose
    attempt is not settled or rejected is parked. Enrolled attempts settle
    through the funder delivery lane.
    """
    tenant_id, usage_event_key, _, _, _ = _decode_payload(payload)
    if get_current_tenant() != tenant_id:
        raise ValueError("Provider dispatch attempt does not belong to the active tenant")
    row = (
        (
            await session.execute(
                sa.text("""
                SELECT p.phase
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


__all__ = [
    "HANDLER_PROVIDER_DISPATCH_ATTEMPT",
    "PROVIDER_DISPATCH_ATTEMPT_SCHEMA",
    "STALE_DISPATCH_ERROR_TYPE",
    "ProviderDispatchAttempt",
    "arm_provider_dispatch_attempt",
    "cancel_provider_dispatch_attempt",
    "load_provider_dispatch_attempt",
    "observe_provider_dispatch_attempts",
    "provider_charge_outstanding",
    "prepare_provider_dispatch_finalization_in_session",
    "record_provider_dispatch_unknown",
    "drain_stale_provider_dispatch_attempt",
]
