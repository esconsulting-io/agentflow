"""Resolve dispatched calls whose charge is unknown from the provider's own records.

A call is ``unknown`` when money may have moved but AgentFlow never received
its charge. OpenRouter keeps every generation's exact cost behind
``GET /generation?id=``; when the call's generation id was observed, that
record settles the call exactly, including after its hold has expired. Calls
with no provider record keep their hold until ``expire_unknown_holds``.
"""

from decimal import Decimal
import time
from typing import Any

import httpx
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.billing.late_receipts import settle_unknown_attempt_from_receipt
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.funder_delivery import SessionFactory, bounded_session, require_tenant
from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.llm.billing.provider_receipts import ProviderCostReceipt
from agentflow_core.llm.tenant_resolution import resolve_tenant_litellm_credentials
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.provider_ids import OPENROUTER_PROVIDER_ID
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceSnapshot
from agentflow_core.utils.http_client import create_http_client

# OpenRouter credentials carry ``base_url`` only when OPENROUTER_API_BASE is set
# (``openrouter_litellm_params``); without it LiteLLM dispatches to this route.
LITELLM_OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"
LOOKUP_BATCH = 10
LOOKUP_DEADLINE_SECONDS = 20
# OpenRouter publishes a generation seconds after it ends; a still-missing one
# is retried at most this often, and not beyond the month after its budget month.
LOOKUP_RETRY_SECONDS = 600
LOOKUP_HORIZON_DAYS = 62
# One call's lookup or settlement failing must not block the others: provider
# transport/status errors, malformed generation records, credential resolution
# (RuntimeError) and the accounting write (LLMUsageAccountingError, a RuntimeError).
_LOOKUP_FAILURES = (httpx.HTTPError, KeyError, TypeError, ValueError, RuntimeError, SQLAlchemyError)
logger = get_logger()


async def settle_unknown_from_openrouter(sessions: SessionFactory, redis: Any, *, tenant_id: str) -> int:
    """Settle unknown OpenRouter calls whose generation OpenRouter has recorded."""
    require_tenant(tenant_id)
    async with bounded_session(sessions) as session:
        rows = (
            (
                await session.execute(
                    sa.text("""
            SELECT p.attempt_id, p.usage_event_key, p.evidence -> 'dispatch_evidence' AS dispatch,
                   t.payload ->> 'provider_generation_id' AS generation_id, t.payload ->> 'reason' AS reason
            FROM provider_attempt_evidence p
            JOIN provider_attempt_transitions t ON t.attempt_id=p.attempt_id AND t.phase='unknown'
            WHERE p.tenant_name=:tenant AND p.phase='unknown' AND p.provider=:provider
              AND t.payload ? 'provider_generation_id'
              AND p.created_at > now()-make_interval(days => :horizon)
            ORDER BY random() LIMIT :limit
        """),
                    {
                        "tenant": tenant_id,
                        "provider": OPENROUTER_PROVIDER_ID,
                        "horizon": LOOKUP_HORIZON_DAYS,
                        "limit": LOOKUP_BATCH,
                    },
                )
            )
            .mappings()
            .all()
        )
    # Random order: calls still backing off can never starve the others.
    settled = 0
    deadline = time.monotonic() + LOOKUP_DEADLINE_SECONDS
    for row in rows:
        if time.monotonic() >= deadline:
            break
        backoff = f"agentflow:budget:generation-lookup:{row['attempt_id']}"
        if not await redis.set(backoff, "1", nx=True, ex=LOOKUP_RETRY_SECONDS):
            continue
        try:
            generation = await _openrouter_generation(
                tenant_id, row["attempt_id"], row["dispatch"], row["generation_id"]
            )
            if generation is not None:
                settled += await _settle(tenant_id, row, generation)
        except _LOOKUP_FAILURES:
            # The call stays unknown with its hold (or expiry); retried after backoff.
            logger.error(
                "OpenRouter generation lookup could not settle an unknown charge",
                event="budget_unknown_generation_lookup_failed",
                data={"tenant_id": tenant_id, "attempt_id": str(row["attempt_id"])},
                exc_info=True,
            )
    return settled


async def _openrouter_generation(
    tenant_id: str, attempt_id: Any, dispatch: dict[str, Any], generation_id: str
) -> dict | None:
    credentials = await resolve_tenant_litellm_credentials(tenant_id, dispatch["model_name"])
    api_key = credentials.params.get("api_key")
    if credentials.credential_version_id != dispatch["credential_version_id"] or not api_key:
        # Only the credential that dispatched the call can read its generation;
        # the call stays unknown until its hold expires.
        logger.warning(
            "OpenRouter generation lookup skipped: the dispatching credential is no longer active",
            event="budget_unknown_generation_lookup_skipped",
            data={
                "tenant_id": tenant_id,
                "attempt_id": str(attempt_id),
                "dispatch_credential_version_id": dispatch["credential_version_id"],
                "active_credential_version_id": credentials.credential_version_id,
                "api_key_present": bool(api_key),
            },
        )
        return None
    base_url = credentials.params.get("base_url", LITELLM_OPENROUTER_API_BASE).rstrip("/")
    async with create_http_client(timeout=5) as client:
        response = await client.get(
            f"{base_url}/generation",
            params={"id": generation_id},
            headers={"Authorization": f"Bearer {api_key}"},
        )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    generation = response.json(parse_float=Decimal)["data"]
    if generation["id"] != generation_id:
        raise ValueError("OpenRouter returned a different generation")
    return generation


async def _settle(tenant_id: str, row: Any, generation: dict[str, Any]) -> int:
    dispatch = row["dispatch"]
    snapshot = dispatch["price_snapshot"]
    attempt = ProviderDispatchAttempt(
        attempt_id=str(row["attempt_id"]),
        tenant_id=tenant_id,
        usage_event_key=row["usage_event_key"],
        price_snapshot=AttemptPriceSnapshot.from_payload(snapshot) if snapshot is not None else None,
        funding=AttemptFundingEvidence.model_validate(dispatch["funding"]),
    )
    total = generation["total_cost"]
    # JSON integers are already exact; parse_float=Decimal handles fractions.
    if type(total) is int:
        total = Decimal(total)
    if type(total) is not Decimal or not total.is_finite() or total < 0:
        raise ValueError("OpenRouter generation has no exact total_cost")
    recorded = await settle_unknown_attempt_from_receipt(
        attempt,
        dispatch_evidence=dispatch,
        receipt=ProviderCostReceipt(
            total_cost_usd=total, source="openrouter_generation", reference=row["generation_id"]
        ),
        observed_model_name=generation["model"],
        input_tokens=generation["native_tokens_prompt"],
        output_tokens=generation["native_tokens_completion"],
        # OpenRouter reports null for a meter the route does not have.
        cached_tokens=generation["native_tokens_cached"] or 0,
        reasoning_tokens=generation["native_tokens_reasoning"] or 0,
        unknown_reason=row["reason"],
    )
    if not recorded:
        return 0
    logger.info(
        "Unknown charge settled from the provider's generation record",
        event="budget_unknown_charge_settled_from_provider",
        data={
            "tenant_id": tenant_id,
            "attempt_id": str(attempt.attempt_id),
            "generation_id": row["generation_id"],
            "charge_usd": str(total),
        },
    )
    return 1


__all__ = ["settle_unknown_from_openrouter"]
