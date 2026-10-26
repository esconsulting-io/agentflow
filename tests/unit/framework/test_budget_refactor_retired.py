"""The provider-extensible budget subsystem must stay out of service.

It failed closed on any database carrying usage history, which refused every
provider call. Enforcement is the legacy monthly-cap path again. These tests pin
the three things that keep it retired, because each one silently re-arms it.
"""

from __future__ import annotations

import pytest

from framework.workers import scheduled_job_handlers as handlers

RETIRED_JOB_TYPES = frozenset(
    {
        "budget_period_partitions",
        "budget_schema_activation",
        "budget_usage_rollup",
        "budget_counter_reconciliation",
        "budget_redis_recovery",
    }
)


@pytest.mark.asyncio
async def test_admission_no_longer_fails_closed_without_a_budget_context() -> None:
    """Retired admission never reserves or fails closed for any tenant context."""

    from framework.llm.litellm_service import _prepare_provider_budget_attempt

    for tenant_id in (None, "acme"):
        assert (
            await _prepare_provider_budget_attempt(
                tenant_id=tenant_id,
                context=None,
                event_key="event-1",
                requested_model="openai/gpt-4o",
                resolved_model="openai/gpt-4o",
                messages=[{"role": "user", "content": "hi"}],
                tools=None,
                max_output_tokens=16,
                operation="chat_completion",
                service_tier=None,
                pricing_version="v1",
            )
            is None
        )


def test_no_budget_job_is_scheduled_or_registered() -> None:
    """Leaving these seeded would keep the retired subsystem running hourly."""

    from framework.workers import scheduled_job_worker

    seeded = {spec["job_type"] for spec in handlers.get_scheduled_job_specs()}
    assert seeded & RETIRED_JOB_TYPES == set()

    scheduled_job_worker._HANDLERS.clear()
    handlers.register_all_handlers()
    assert set(scheduled_job_worker._HANDLERS) & RETIRED_JOB_TYPES == set()


@pytest.mark.asyncio
async def test_every_provider_path_is_retired_not_just_chat() -> None:
    """Embeddings, reranking and the credential probe call admission directly.

    They bypass ``_prepare_provider_budget_attempt`` entirely, so retiring only
    that wrapper left all three still raising BudgetEnforcementUnavailable on a
    database with usage history -- the outage this revert exists to end.
    """

    from decimal import Decimal

    from framework.llm.litellm_service import prepare_provider_budget_attempt_with_reservation

    for tenant_id in (None, "acme"):
        assert (
            await prepare_provider_budget_attempt_with_reservation(
                tenant_id=tenant_id,
                context=None,
                event_key="event-1",
                requested_model="openai/text-embedding-3-small",
                resolved_model="openai/text-embedding-3-small",
                reservation_usd=Decimal("0.01"),
                operation="embedding",
                service_tier=None,
                pricing_version="v1",
            )
            is None
        )
