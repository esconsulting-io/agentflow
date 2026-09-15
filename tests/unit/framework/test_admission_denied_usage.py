"""Admission rejection is attempt evidence, not a provider usage delivery."""

from unittest.mock import AsyncMock

import pytest

from framework.llm import litellm_service


@pytest.mark.asyncio
async def test_undispatched_budget_denial_does_not_enqueue_usage(monkeypatch):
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
        error_type="BudgetLimitReached",
        usage_event_key="denied-at-admission",
    )
    assert recorded is False
    enqueue.assert_not_awaited()
