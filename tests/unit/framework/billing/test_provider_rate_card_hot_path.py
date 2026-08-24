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

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from framework.billing import provider_rate_cards
from framework.billing.provider_rate_cards import (
    ProviderRateCard,
    ProviderRateEntry,
    canonical_provider_rate_card_model_id,
    get_effective_rate_card,
    invalidate_provider_rate_card_headers,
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
    from framework.llm.litellm_service import ProviderChargePlan, _captured_rate_card_dimensions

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
        assert _captured_rate_card_dimensions(
            charge_plan=charge_plan,
            model=_PRICED_MODEL,
            service_tier="default",
            billable_input_tokens=1000,
            cache_write_tokens=0,
            cache_write_ttl=None,
        ) == {"service_tier": "default"}

    assert counting.visits == 0


def test_dispatch_preflight_never_scans_a_large_card() -> None:
    from framework.llm.litellm_service import _preflight_provider_rate_card

    card, counting = _instrumented_card()

    for _ in range(25):
        assert _preflight_provider_rate_card(
            rate_card=card,
            model=_PRICED_MODEL,
            operation="chat_completion",
            request_dimensions={"service_tier": "default"},
        ) == {"service_tier": "default"}

    assert counting.visits == 0


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _FakeResult:
        return self

    def one(self) -> dict[str, Any]:
        return self._rows[0]

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _FakeConnection:
    def __init__(self, engine: _FakeEngine) -> None:
        self._engine = engine

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, statement: Any) -> _FakeResult:
        columns = {column.name for column in statement.selected_columns}
        if "registered_provider" in columns:
            self._engine.header_queries += 1
            return _FakeResult([self._engine.header_row])
        self._engine.entry_queries += 1
        return _FakeResult(self._engine.entry_rows)


class _FakeEngine:
    def __init__(self, card: ProviderRateCard) -> None:
        self.header_queries = 0
        self.entry_queries = 0
        self.header_row = {
            "registered_provider": card.provider,
            "registered_scope_kind": "platform",
            "registered_pricing_authorization": "standard_list",
            "rate_card_id": card.rate_card_id,
            "billing_scope_id": card.billing_scope_id,
            "provider": card.provider,
            "source": card.source,
            "source_version": card.source_version,
            "content_digest": card.digest,
            "currency": card.currency,
            "effective_from": card.effective_from,
        }
        self.entry_rows = [
            {
                "entry_digest": entry.digest,
                "model": entry.model,
                "operation": entry.operation,
                "meter": entry.meter,
                "unit": entry.unit,
                "unit_size": entry.unit_size,
                "unit_price": entry.unit_price,
                "dimensions": dict(entry.dimensions),
            }
            for entry in card.entries
        ]

    def connect(self) -> _FakeConnection:
        return _FakeConnection(self)


@pytest.fixture
def _fake_control_database(monkeypatch: pytest.MonkeyPatch) -> _FakeEngine:
    card = _large_card()
    engine = _FakeEngine(card)
    monkeypatch.setattr(provider_rate_cards, "control_database_engine", lambda: engine)
    monkeypatch.setattr(provider_rate_cards, "_require_store", lambda: "00000000-0000-4000-8000-000000000001")
    monkeypatch.setattr(provider_rate_cards, "ensure_control_database_identity", _noop)
    provider_rate_cards._rate_card_cache.clear()
    invalidate_provider_rate_card_headers()
    yield engine
    provider_rate_cards._rate_card_cache.clear()
    invalidate_provider_rate_card_headers()


async def _noop() -> None:
    return None


async def _resolve() -> ProviderRateCard | None:
    return await get_effective_rate_card(
        provider="openai",
        billing_scope_id="pbs_platform_openai",
        effective_at=datetime.now(timezone.utc),
    )


@pytest.mark.asyncio
async def test_header_query_runs_once_per_ttl_window(_fake_control_database: _FakeEngine) -> None:
    cards = [await _resolve() for _ in range(20)]

    assert all(card is not None and card.rate_card_id == "prc_openai_large" for card in cards)
    assert _fake_control_database.header_queries == 1
    assert _fake_control_database.entry_queries == 1


@pytest.mark.asyncio
async def test_publication_invalidates_the_cached_card_selection(_fake_control_database: _FakeEngine) -> None:
    await _resolve()
    assert _fake_control_database.header_queries == 1

    invalidate_provider_rate_card_headers()
    await _resolve()

    assert _fake_control_database.header_queries == 2
    # The card itself is immutable and still cached by id + digest.
    assert _fake_control_database.entry_queries == 1


@pytest.mark.asyncio
async def test_a_historical_query_never_reuses_the_current_selection(_fake_control_database: _FakeEngine) -> None:
    await _resolve()
    assert _fake_control_database.header_queries == 1

    await get_effective_rate_card(
        provider="openai",
        billing_scope_id="pbs_platform_openai",
        effective_at=datetime.now(timezone.utc) - timedelta(days=30),
    )

    assert _fake_control_database.header_queries == 2
