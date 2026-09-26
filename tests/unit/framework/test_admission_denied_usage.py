"""Admission rejection is attempt evidence, not a provider usage delivery."""

from unittest.mock import AsyncMock

import pytest

from framework.llm import litellm_service


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", ["BudgetLimitReached", "BudgetEnforcementUnavailable"])
async def test_undispatched_budget_denial_does_not_enqueue_usage(monkeypatch, error_type):
    enqueue = AsyncMock(return_value=True)
    monkeypatch.setattr(litellm_service, "_enqueue_llm_usage_event_payload", enqueue)
    recorded = await litellm_service.record_llm_usage_event(
        tenant_id="tenant-a",
        context=None,
        model="openai/gpt-5.4-mini",
        input_tokens=0,
        output_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        success=False,
        error_type=error_type,
        usage_event_key="denied-at-admission",
    )
    assert recorded is False
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_started", [False, True])
async def test_predispatch_database_failure_does_not_enqueue_provider_usage(monkeypatch, provider_started):
    enqueue = AsyncMock(return_value=True)
    unknown = AsyncMock()
    monkeypatch.setattr(litellm_service, "_enqueue_llm_usage_event_payload", enqueue)
    monkeypatch.setattr(litellm_service, "record_provider_dispatch_unknown", unknown)
    attempt = object() if provider_started else None
    await litellm_service._record_failed_provider_attempt(
        tenant_id="tenant-a",
        context=None,
        model="openai/gpt-5.4-mini",
        usage_event_key="failed-before-dispatch",
        duration_ms=2000,
        error_type="DBAPIError",
        operation="responses_api",
        stream=False,
        reasoning_effort=None,
        provider_started=provider_started,
        no_spend_proven=False,
        provider_request_id=None,
        budget_reservations=None,
        provider_dispatch_attempt=attempt,
    )
    enqueue.assert_not_awaited()
    if provider_started:
        unknown.assert_awaited_once_with(attempt, reason="DBAPIError")
    else:
        unknown.assert_not_awaited()
