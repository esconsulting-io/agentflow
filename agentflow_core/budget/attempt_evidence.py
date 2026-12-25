"""Tenant-local durable lifecycle, with no Redis or provider I/O in transactions."""

from datetime import datetime
from decimal import Decimal
import hashlib
import json
from typing import Any, Literal
import uuid

import sqlalchemy as sa

from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.funder_delivery import append_funder_outcome_in_session
from agentflow_core.budget.identity import BudgetPeriod, canonical_budget_subject_key_for
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload

AttemptPhase = Literal["pre_dispatch", "dispatchable", "unknown", "settled", "rejected"]
_NEXT = {
    "pre_dispatch": {"dispatchable", "rejected"},
    "dispatchable": {"unknown", "settled", "rejected"},
    "unknown": {"settled", "rejected"},
    "settled": set(),
    "rejected": set(),
}


def _require_tenant(tenant_id: str) -> None:
    if get_current_tenant() != tenant_id:
        raise ValueError("Attempt evidence does not belong to the active tenant")


async def prepare_attempt_in_session(
    session: Any,
    *,
    tenant_id: str,
    usage_event_key: str,
    evidence: dict[str, Any],
    created_at: datetime,
) -> sa.RowMapping:
    """Persist one pre-dispatch identity. Admission grants permission to send.

    Reusing an attempt key must not permit a second provider dispatch. Outcomes
    can be replayed, but callers must generate a new key for a new paid retry.
    """
    _require_tenant(tenant_id)
    funding = AttemptFundingEvidence.model_validate(evidence["dispatch_evidence"]["funding"])
    if funding.tenant_id != tenant_id:
        raise ValueError("Attempt funding tenant does not match dispatch tenant")
    encoded = json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False)
    dispatch = evidence["dispatch_evidence"]
    snapshot = dispatch.get("price_snapshot")
    ceiling = snapshot["ceiling_usd"] if snapshot is not None else dispatch.get("reservation_ceiling_usd")
    context = funding.context
    attempt_id = str(uuid.uuid4())
    inserted = await session.execute(
        sa.text("""
            INSERT INTO provider_attempt_evidence (
                attempt_id, tenant_name, usage_event_key, created_at, phase,
                provider, model_name, budget_provider, budget_subject_key,
                attribution_subject_key, budget_period_start, reserved_ceiling_usd, evidence, evidence_digest
            ) VALUES (
                :id, :tenant, :key, :created, 'pre_dispatch', :provider, :model, :budget_provider,
                :funder, :attribution, :period, :ceiling, CAST(:evidence AS jsonb), :digest
            ) RETURNING attempt_id, tenant_name, budget_subject_key, budget_period_start,
                        evidence_digest, reserved_ceiling_usd, phase, evidence
        """),
        {
            "id": uuid.UUID(attempt_id),
            "tenant": tenant_id,
            "key": usage_event_key,
            "created": created_at,
            "provider": dispatch["provider"],
            "model": dispatch["model_name"],
            "budget_provider": context.provider if context is not None else None,
            "funder": canonical_budget_subject_key_for(context.funder_subject, context_provider=context.provider)
            if context is not None
            else None,
            "attribution": canonical_budget_subject_key_for(
                context.effective_attribution_subject, context_provider=context.provider
            )
            if context is not None
            else None,
            "period": BudgetPeriod.from_instant(funding.captured_at).period_start,
            "ceiling": Decimal(ceiling) if ceiling is not None else None,
            "evidence": encoded,
            "digest": hashlib.sha256(encoded.encode()).hexdigest(),
        },
    )
    return inserted.mappings().one()


async def claim_prepared_attempt_in_session(
    session: Any, *, attempt_id: uuid.UUID, tenant_id: str, usage_event_key: str
) -> bool:
    """Advance a prepared attempt exactly once, appending its dispatch transition atomically."""
    _require_tenant(tenant_id)
    claimed = await session.scalar(
        sa.text("""
            WITH transition AS (
                INSERT INTO provider_attempt_transitions(attempt_id, phase, payload)
                SELECT attempt_id, 'dispatchable', '{}'::jsonb
                FROM provider_attempt_evidence
                WHERE attempt_id=:id AND tenant_name=:tenant AND usage_event_key=:key
                      AND phase='pre_dispatch'
                FOR UPDATE
                RETURNING attempt_id
            )
            UPDATE provider_attempt_evidence SET phase='dispatchable'
            WHERE attempt_id IN (SELECT attempt_id FROM transition)
            RETURNING attempt_id
        """),
        {"id": attempt_id, "tenant": tenant_id, "key": usage_event_key},
    )
    return claimed is not None


async def transition_attempt_in_session(
    session: Any,
    *,
    attempt_id: str,
    tenant_id: str,
    usage_event_key: str,
    phase: AttemptPhase,
    payload: dict[str, Any],
) -> bool:
    """Append one transition and update only its per-attempt state projection.

    Serialize only the same attempt, never a shared tenant/funder aggregate.
    Returns false for an identical replay; a divergent terminal outcome fails.
    The caller commits outcome plus delivery intent in this same transaction.
    """
    _require_tenant(tenant_id)
    if phase not in _NEXT:
        raise ValueError("Unknown attempt phase")
    params = {"id": uuid.UUID(attempt_id), "tenant": tenant_id, "key": usage_event_key}
    row = (
        (
            await session.execute(
                sa.text(
                    "SELECT phase, evidence FROM provider_attempt_evidence "
                    "WHERE attempt_id = :id AND tenant_name = :tenant AND usage_event_key = :key FOR UPDATE"
                ),
                params,
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise ValueError("Attempt identity does not match durable evidence")
    if phase == "settled" or (phase == "rejected" and "usage_event_key" in payload):
        event = LlmUsageOutboxPayload.decode(payload)
        dispatch = row["evidence"]["dispatch_evidence"]
        funding = AttemptFundingEvidence.model_validate(dispatch["funding"])
        if event.tenant_name != tenant_id or event.usage_event_key != usage_event_key:
            raise ValueError("Attempt outcome identity mismatch")
        if not funding.matches(event):
            raise ValueError("Attempt outcome differs from captured funding identity")
        if (event.price_snapshot.to_payload() if event.price_snapshot is not None else None) != dispatch.get(
            "price_snapshot"
        ):
            raise ValueError("Attempt outcome differs from captured pricing")
        for field in ("provider", "installation_id", "billing_scope_id", "credential_version_id"):
            # No-spend observations have no execution charge envelope. Their
            # billing identity remains available on the immutable attempt.
            if phase == "rejected" and field != "provider" and getattr(event, field) is None:
                continue
            if getattr(event, field) != dispatch.get(field):
                raise ValueError(f"Attempt outcome differs from captured {field}")
        if phase == "settled" and (
            event.execution_charge is None or event.execution_charge.source == "estimated_ceiling"
        ):
            raise ValueError("Settled attempt requires measured charge evidence")
        if phase == "rejected" and (event.success or event.execution_charge is not None):
            raise ValueError("Rejected attempt cannot contain a paid outcome")
    if phase not in _NEXT[row["phase"]]:
        # The locked, acyclic phase projection proves a forward transition has
        # not happened before. Only a replay needs the prior immutable payload.
        # Keep this a separate READ COMMITTED statement: a caller that waited
        # for the attempt lock must see the preceding writer's committed row.
        existing = (
            await session.execute(
                sa.text("SELECT payload FROM provider_attempt_transitions WHERE attempt_id = :id AND phase = :phase"),
                {"id": params["id"], "phase": phase},
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing != payload:
                raise ValueError("Attempt transition conflicts with immutable outcome")
            return False
        raise ValueError(f"Invalid attempt transition from {row['phase']} to {phase}")
    await session.execute(
        sa.text(
            "WITH transition AS ("
            "INSERT INTO provider_attempt_transitions(attempt_id, phase, payload) "
            "VALUES (:id, :phase, CAST(:payload AS jsonb)) RETURNING attempt_id"
            ") UPDATE provider_attempt_evidence SET phase = :phase "
            "WHERE attempt_id IN (SELECT attempt_id FROM transition)"
        ),
        {"id": params["id"], "phase": phase, "payload": json.dumps(payload, allow_nan=False)},
    )

    await append_funder_outcome_in_session(session, attempt_id=params["id"], phase=phase, payload=payload)
    return True
