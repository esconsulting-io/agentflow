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
async def test_provider_admission_is_retired_and_never_reserves() -> None:
    """Admission returns None so nothing downstream has a reservation to settle.

    Every caller already treats None as "no attempt" -- that was the parameter's
    default before the refactor -- so this is the whole retirement.
    """

    from framework.llm.litellm_service import _prepare_provider_budget_attempt

    attempt = await _prepare_provider_budget_attempt(
        tenant_id="acme",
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

    assert attempt is None


@pytest.mark.asyncio
async def test_admission_no_longer_fails_closed_without_a_budget_context() -> None:
    """The refusal that took every environment down must not be reachable."""

    from framework.llm.litellm_service import _prepare_provider_budget_attempt

    # Previously raised BudgetEnforcementUnavailable on both counts.
    for tenant_id in (None, "acme"):
        assert (
            await _prepare_provider_budget_attempt(
                tenant_id=tenant_id,
                context=None,
                event_key="event-1",
                requested_model="openai/gpt-4o",
                resolved_model="openai/gpt-4o",
                messages=[],
                tools=None,
                max_output_tokens=None,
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


def test_legacy_enforcement_is_still_the_wired_producer() -> None:
    """``check_and_reserve_tenant_capacity`` must feed the reservation bundle.

    The refactor left every consumer of the bundle wired and replaced only its
    producer with an empty one; if that regresses, budget caps stop applying
    while every test that only checks release behaviour still passes.
    """

    import inspect

    from framework.llm import litellm_service

    source = inspect.getsource(litellm_service._resolve_litellm_credentials_with_governance)
    assert "budget_reservations = await check_and_reserve_tenant_capacity(" in source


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


def test_provider_batches_do_not_depend_on_retired_admission() -> None:
    """The batch submit path rejected a null attempt, so retirement broke it.

    Batches now record usage through the legacy aggregate path again, as they
    did before the refactor.
    """

    from pathlib import Path

    from framework.batch import processor

    source = Path(processor.__file__).read_text(encoding="utf-8")

    assert "prepare_chat_provider_budget_attempt" not in source
    assert "provider_budget_attempt" not in source
    assert "budget admission did not produce an attempt" not in source
