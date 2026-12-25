"""A pricing gap discovered after the provider was paid must not lose the charge.

The chat path was converted to record an estimated ceiling instead of raising
once the spend had already happened; embedding and rerank still raised. Both
preflight only the model AgentFlow *requested* -- when the provider serves a
different model id and no rate exists for it, the work has been done and billed
and raising there drops the charge entirely. That under-reports spend, which is
the one direction accounting is never allowed to fail in.

The conversion is deliberately not a fallback to zero: with no ceiling basis at
all (no card entry for the requested model, no held reservation) the original
error still propagates, because an unbounded charge is worse than a loud one.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.knowledge.rerankers import litellm_reranker as reranker_module
from agentflow_core.knowledge.rerankers.litellm_reranker import LiteLLMReranker
from agentflow_core.llm.billing import usage_recording
from agentflow_core.llm.billing.errors import ProviderChargeUnknownError
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from agentflow_core.llm.billing.provider_usage_recording import record_raw_embedding_usage

_EFFECTIVE_AT = datetime(2026, 8, 23, tzinfo=timezone.utc)


def _charge_plan(*, rate_card: ProviderRateCard | None, provider: str, operation: str) -> ProviderChargePlan:
    return ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider=provider,
        operation=operation,
        effective_at=_EFFECTIVE_AT,
        request_dimensions={},
        rate_card=rate_card,
    )


def _embedding_card(model: str) -> ProviderRateCard:
    return ProviderRateCard(
        rate_card_id="prc_openai_embedding",
        billing_scope_id="billing-scope-test",
        provider="openai",
        source="openai_pricing",
        source_version="2026-08-23",
        currency="USD",
        effective_from=_EFFECTIVE_AT,
        entries=(
            ProviderRateEntry(
                model=model,
                operation="embedding",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1"),
                unit_price=Decimal("0.00000002"),
                dimensions={},
            ),
        ),
    )


async def test_embedding_ceiling_prices_the_requested_model_against_the_captured_card(monkeypatch) -> None:
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record_usage)
    requested = "openai/text-embedding-4-large"

    await record_raw_embedding_usage(
        tenant_id="tenant-a",
        context=None,
        model=requested,
        requested_model_name=requested,
        resolved_model_name=requested,
        response=SimpleNamespace(
            model="text-embedding-4-large-2026-09-01",
            usage=SimpleNamespace(prompt_tokens=1000, total_tokens=1000),
        ),
        duration_ms=12,
        charge_plan=_charge_plan(
            rate_card=_embedding_card(requested),
            provider="openai",
            operation="embedding",
        ),
    )

    payload = record_usage.await_args.kwargs
    # The requested model's own published rate.
    assert payload["total_cost_usd"] == Decimal("0.00002")
    assert payload["pricing_basis"]["cost_source"] == "estimated_ceiling"
    assert payload["pricing_basis"]["ceiling_basis"] == "captured_rate_card"


async def test_embedding_with_no_ceiling_basis_still_raises(monkeypatch) -> None:
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record_usage)

    with pytest.raises(ProviderChargeUnknownError):
        await record_raw_embedding_usage(
            tenant_id="tenant-a",
            context=None,
            model="openai/text-embedding-4-large",
            requested_model_name="openai/text-embedding-4-large",
            resolved_model_name="openai/text-embedding-4-large",
            response=SimpleNamespace(
                model="text-embedding-4-large-2026-09-01",
                usage=SimpleNamespace(prompt_tokens=1000, total_tokens=1000),
            ),
            duration_ms=12,
            charge_plan=_charge_plan(rate_card=None, provider="openai", operation="embedding"),
        )

    record_usage.assert_not_awaited()


async def test_rerank_with_no_ceiling_basis_still_raises(monkeypatch) -> None:
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)

    with pytest.raises(ProviderChargeUnknownError):
        await LiteLLMReranker(model="cohere/rerank-latest")._record_rerank_usage(
            tenant_id="tenant-a",
            requested_model="cohere/rerank-latest",
            resolved_model="cohere/rerank-latest",
            response=SimpleNamespace(model="rerank-v9-preview", usage={"search_units": 2}),
            document_count=8,
            duration_ms=12,
            success=True,
            charge_plan=_charge_plan(rate_card=None, provider="cohere", operation="rerank"),
        )

    record_usage.assert_not_awaited()
