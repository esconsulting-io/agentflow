"""Pricing a request must not depend on how many models a rate card carries.

The production catalog card carries ~784 models and tens of thousands of
entries. Every LLM, embedding, and rerank dispatch prices against it twice
(preflight, then settlement), so any per-call full scan of ``entries`` is paid
on the request path. These tests pin the two properties that keep it flat: the
card answers model/operation questions from an index built once, and the
"which card is effective" query is resolved from a short-lived cache rather
than re-run per dispatch.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from agentflow_core.llm.billing.provider_rate_cards import (
    ProviderRateCard,
    ProviderRateEntry,
    canonical_provider_rate_card_model_id,
    price_provider_rate_card,
)

_CARD_MODEL_COUNT = 250
_PRICED_MODEL = "openai/gpt-5.4-mini-0"


class _CountingEntries(tuple[ProviderRateEntry, ...]):
    """A tuple that records every full traversal of the card's entries."""

    visits: int

    def __new__(cls, entries: tuple[ProviderRateEntry, ...]) -> _CountingEntries:
        instance = super().__new__(cls, entries)
        instance.visits = 0
        return instance

    def __iter__(self) -> Any:
        self.visits += len(self)
        return super().__iter__()


def _large_card() -> ProviderRateCard:
    entries: list[ProviderRateEntry] = []
    for index in range(_CARD_MODEL_COUNT):
        model = f"openai/gpt-5.4-mini-{index}"
        for meter, price in (
            ("input_tokens", "0.000000125"),
            ("output_tokens", "0.000001"),
            ("cache_read_input_tokens", "0.0000000125"),
            ("cache_write_input_tokens", "0.00000015"),
        ):
            entries.append(
                ProviderRateEntry(
                    model=model,
                    operation="chat_completion",
                    meter=meter,
                    unit="token",
                    unit_size=Decimal("1"),
                    unit_price=Decimal(price),
                    dimensions={"service_tier": "default"},
                )
            )
    return ProviderRateCard(
        rate_card_id="prc_openai_large",
        billing_scope_id="pbs_platform_openai",
        provider="openai",
        source="openai_pricing",
        source_version="2026-08-23",
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=tuple(entries),
    )


def _instrumented_card() -> tuple[ProviderRateCard, _CountingEntries]:
    card = _large_card()
    counting = _CountingEntries(card.entries)
    object.__setattr__(card, "entries", counting)
    return card, counting


def test_pricing_a_large_card_never_scans_its_entries() -> None:
    from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
    from agentflow_core.llm.billing.provider_usage_pricing import captured_rate_card_dimensions

    card, counting = _instrumented_card()
    assert len(card.entries) == _CARD_MODEL_COUNT * 4
    dimensions = {"service_tier": "default"}
    charge_plan = ProviderChargePlan(
        installation_id="00000000-0000-4000-8000-000000000001",
        billing_scope_id="pbs_platform_openai",
        credential_version_id="pcv_openai_1",
        provider="openai",
        operation="chat_completion",
        effective_at=datetime(2026, 8, 23, tzinfo=timezone.utc),
        request_dimensions=dimensions,
        rate_card=card,
    )

    for _ in range(25):
        assert (
            canonical_provider_rate_card_model_id(
                rate_card=card,
                model=_PRICED_MODEL,
                operation="chat_completion",
            )
            == _PRICED_MODEL
        )
        charge = price_provider_rate_card(
            rate_card=card,
            model=_PRICED_MODEL,
            operation="chat_completion",
            request_dimensions=dimensions,
            meter_quantities={"input_tokens": Decimal(1000), "output_tokens": Decimal(50)},
        )
        assert charge.total == Decimal("0.000175")
        assert captured_rate_card_dimensions(
            charge_plan=charge_plan,
            model=_PRICED_MODEL,
            service_tier="default",
            billable_input_tokens=1000,
            cache_write_tokens=0,
            cache_write_ttl=None,
        ) == {"service_tier": "default"}

    assert counting.visits == 0


def test_dispatch_preflight_never_scans_a_large_card() -> None:
    from agentflow_core.llm.billing.provider_charge_plan import _preflight_provider_rate_card

    card, counting = _instrumented_card()

    for _ in range(25):
        assert _preflight_provider_rate_card(
            rate_card=card,
            model=_PRICED_MODEL,
            operation="chat_completion",
            request_dimensions={"service_tier": "default"},
        ) == {"service_tier": "default"}

    assert counting.visits == 0
