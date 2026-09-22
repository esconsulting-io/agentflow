from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from framework.billing.attempt_price_snapshot import AttemptPriceSnapshot
from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt
from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from framework.budget.context import BudgetContext, BudgetSubject
from framework.llm.litellm_service import (
    ProviderChargePlan,
    _BudgetReservationBundle,
    arm_provider_dispatch_accounting as real_arm_provider_dispatch_accounting,
)
from framework.observability.usage_context import LLMUsageContext

pytestmark = [pytest.mark.component, pytest.mark.fast]

_MODEL = "bedrock/us.anthropic.claude-sonnet-4-6"


def _charge_plan() -> ProviderChargePlan:
    effective_at = datetime(2026, 8, 1, tzinfo=UTC)
    digest = "a" * 64
    entries = tuple(
        ProviderRateEntry(
            model=_MODEL,
            operation="chat_completion",
            meter=meter,
            unit="token",
            unit_size=Decimal(1000),
            unit_price=price,
            dimensions={"service_tier": "default", "long_context_tier": "standard"},
        )
        for meter, price in (
            ("input_tokens", Decimal("0.003")),
            ("output_tokens", Decimal("0.015")),
        )
    )
    return ProviderChargePlan(
        installation_id="installation-xplor",
        billing_scope_id="scope-xplor",
        credential_version_id="credential-xplor",
        provider="bedrock",
        operation="chat_completion",
        effective_at=effective_at,
        request_dimensions={"service_tier": "default"},
        rate_card=ProviderRateCard(
            rate_card_id=f"extension-model-spec:{digest}",
            billing_scope_id=None,
            provider="bedrock",
            source="extension_model_spec:xplor-bedrock:model_policy.py",
            source_version="xplor-bedrock-2026-08-01",
            currency="USD",
            effective_from=effective_at,
            entries=entries,
        ),
        pricing_authority="extension_model_spec",
        extension_pricing_digest=digest,
        requires_price_snapshot=True,
    )


async def test_paid_provider_entry_follows_durable_snapshot_and_dispatchable_mark(monkeypatch) -> None:
    from framework.llm import litellm_service

    events: list[str] = []

    async def persist_pre_dispatch(**kwargs):
        events.append("snapshot_durable")
        snapshot = AttemptPriceSnapshot.from_payload(kwargs["dispatch_evidence"]["price_snapshot"])
        assert snapshot.model_name == _MODEL
        assert snapshot.ceiling_usd == Decimal("0.0018")
        assert snapshot.conservative is False
        assert snapshot.source_reference == _charge_plan().rate_card_id
        return ProviderDispatchAttempt(
            attempt_id="attempt-xplor",
            tenant_id="tenant-xplor",
            usage_event_key="event-xplor",
            price_snapshot=snapshot,
        )

    async def paid_provider_call():
        events.append("paid_provider")

    async def admit(*_args):
        events.append("budget_admitted")

    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://control")
    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr("framework.budget.funder_runtime.runtime_authority", lambda: object())
    monkeypatch.setattr("framework.budget.funder_runtime.load_runtime_fence", AsyncMock(return_value=object()))
    monkeypatch.setattr("framework.budget.funder_admission.admit_prepared_attempt", admit)
    monkeypatch.setattr(litellm_service._litellm_any, "token_counter", lambda **_kwargs: 100)
    monkeypatch.setattr(litellm_service, "arm_provider_dispatch_attempt", persist_pre_dispatch)
    reservations = _BudgetReservationBundle()

    attempt = await real_arm_provider_dispatch_accounting(
        tenant_id="tenant-xplor",
        model=_MODEL,
        usage_event_key="event-xplor",
        budget_reservations=reservations,
        charge_plan=_charge_plan(),
        request_params={"messages": [{"role": "user", "content": "Hello"}], "max_tokens": 100},
        context=LLMUsageContext(
            budget_context=BudgetContext(
                provider="xplor",
                funder_subject=BudgetSubject(provider="xplor", subject_type="hq_pool", subject_id="hq-test"),
                attribution_subject=BudgetSubject(provider="xplor", subject_type="account", subject_id="account-test"),
            )
        ),
    )
    assert attempt is not None and attempt.price_snapshot is not None
    await paid_provider_call()

    assert events == ["snapshot_durable", "budget_admitted", "paid_provider"]
