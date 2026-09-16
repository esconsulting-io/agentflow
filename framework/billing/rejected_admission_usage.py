"""Retire synthetic usage only when retained admission evidence proves no dispatch."""

import json
from typing import Any

import sqlalchemy as sa

from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger


async def archive_rejected_admission_usage(session: Any, event: LlmUsageOutboxPayload, payload: dict) -> bool:
    """One indexed, idempotent archive write in the outbox delivery transaction.

    Never infer no spend from a zero amount alone. The only eligible terminal
    outcome is an admission rejection with no dispatch permission in its history.
    Exception labels are not dispatch evidence: older callers persisted database
    or timeout wrappers instead of the underlying admission exception.
    No attempt, balance, reservation, or ledger row is changed here.
    """
    if (
        event.accounting_contract_version != 1
        or event.success
        or event.execution_charge is not None
        or any(
            (
                event.input_tokens,
                event.output_tokens,
                event.cached_tokens,
                event.cache_write_tokens,
                event.reasoning_tokens,
                event.input_cost_usd,
                event.output_cost_usd,
                event.cached_cost_usd,
                event.cache_write_cost_usd,
                event.total_cost_usd,
            )
        )
    ):
        return False
    if event.tenant_name != get_current_tenant():
        raise ValueError("Rejected admission usage does not belong to the active tenant")
    decision = await session.scalar(
        sa.text("""
        WITH observed AS MATERIALIZED (
            SELECT a.attempt_id, a.phase,
                a.provider=:provider AS provider_matches, a.model_name=:model AS model_matches,
                EXISTS (SELECT 1 FROM provider_attempt_transitions t
                    WHERE t.attempt_id=a.attempt_id AND t.phase='rejected' AND t.payload IN (
                    '{"reason":"admission_did_not_authorize_dispatch"}'::jsonb,
                    '{"reason":"user_admission_did_not_authorize_dispatch"}'::jsonb)) AS rejection_reason_matches,
                EXISTS (SELECT 1 FROM provider_attempt_transitions other
                    WHERE other.attempt_id=a.attempt_id AND other.phase<>'rejected') AS other_transition_exists
            FROM provider_attempt_evidence a WHERE a.usage_event_key=:key AND a.tenant_name=:tenant
        ), eligible AS MATERIALIZED (
            SELECT attempt_id FROM observed WHERE phase='rejected'
                AND provider_matches AND model_matches AND rejection_reason_matches AND NOT other_transition_exists
        ), archived AS (
            INSERT INTO rejected_admission_usage_archive(usage_event_key,usage_event_digest,attempt_id,payload)
            SELECT :key,:digest,attempt_id,CAST(:payload AS jsonb) FROM eligible
            ON CONFLICT (usage_event_key,usage_event_digest) DO NOTHING
        ) SELECT jsonb_build_object(
            'eligible_attempt_id', (SELECT attempt_id FROM eligible),
            'attempt_id', o.attempt_id, 'attempt_found', o.attempt_id IS NOT NULL, 'phase', o.phase,
            'provider_matches', COALESCE(o.provider_matches, false),
            'model_matches', COALESCE(o.model_matches, false),
            'rejection_reason_matches', COALESCE(o.rejection_reason_matches, false),
            'other_transition_exists', COALESCE(o.other_transition_exists, false)
        ) FROM (SELECT 1) singleton LEFT JOIN observed o ON true
    """),
        {
            "key": event.usage_event_key,
            "tenant": event.tenant_name,
            "provider": event.provider,
            "model": event.model_name,
            "digest": event.usage_event_digest,
            "payload": json.dumps(payload),
        },
    )
    attempt_id = decision.pop("eligible_attempt_id")
    if attempt_id is None:
        # This is a predicate snapshot, not a recovery outcome. The ordinary
        # usage writer still runs; correlate by key/digest with handler_failed.
        # No raw evidence, provider payload, principal, or conversation is logged.
        get_logger().info(
            "Rejected-admission archive not eligible; normal usage persistence follows",
            event="outbox.llm_usage.rejected_admission_not_eligible",
            data={
                "tenant_name": event.tenant_name,
                "usage_event_key": event.usage_event_key,
                "usage_event_digest": event.usage_event_digest,
                **decision,
            },
        )
        return False
    get_logger().info(
        "Prepared synthetic rejected-admission archive; transaction commit and outbox acknowledgement pending",
        event="outbox.llm_usage.rejected_admission_archive_prepared",
        data={
            "tenant_name": event.tenant_name,
            "usage_event_key": event.usage_event_key,
            "attempt_id": str(attempt_id),
            "usage_event_digest": event.usage_event_digest,
        },
    )
    return True
