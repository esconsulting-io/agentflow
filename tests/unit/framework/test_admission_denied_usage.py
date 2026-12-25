"""Admission rejection is attempt evidence, not a provider usage delivery."""

from unittest.mock import AsyncMock

import pytest

from agentflow_core.llm.billing import usage_recording


@pytest.mark.parametrize("error_type", ["BudgetLimitReached", "BudgetEnforcementUnavailable"])
async def test_undispatched_budget_denial_does_not_enqueue_usage(monkeypatch, error_type):
    enqueue = AsyncMock()
    open_database = AsyncMock()
    monkeypatch.setattr(usage_recording, "enqueue_outbox", enqueue)
    monkeypatch.setattr(usage_recording.connection, "get_database", open_database)
    recorded = await usage_recording.record_llm_usage_event(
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
    open_database.assert_not_awaited()


@pytest.mark.parametrize("provider_started", [False, True])
async def test_predispatch_database_failure_does_not_enqueue_provider_usage(monkeypatch, provider_started):
    enqueue = AsyncMock()
    open_database = AsyncMock()
    unknown = AsyncMock()
    monkeypatch.setattr(usage_recording, "enqueue_outbox", enqueue)
    monkeypatch.setattr(usage_recording.connection, "get_database", open_database)
    monkeypatch.setattr(usage_recording, "record_provider_dispatch_unknown", unknown)
    attempt = object() if provider_started else None
    await usage_recording.record_provider_attempt_failure(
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
        provider_dispatch_attempt=attempt,
    )
    enqueue.assert_not_awaited()
    open_database.assert_not_awaited()
    if provider_started:
        unknown.assert_awaited_once_with(attempt, reason="DBAPIError")
    else:
        unknown.assert_not_awaited()
