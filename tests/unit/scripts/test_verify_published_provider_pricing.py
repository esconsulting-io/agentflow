from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts import verify_published_provider_pricing as pricing_check
from scripts.verify_published_provider_pricing import (
    ProviderPublishedPricingError,
    _anthropic_rates,
    _google_rates,
    _openai_rates,
    _PublishedRates,
    _verify,
    _visible_parts,
    _xai_tts_price,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only]


def _openai_table(tier: str, row: str) -> str:
    return f"### {tier} pricing data\n| Model | rates |\n| --- | --- |\n{row}\n"


def test_openai_parser_proves_published_cache_and_long_context_rates() -> None:
    rates = _openai_rates(
        "gpt-5.6-sol",
        _openai_table("Standard", "| gpt-5.6-sol | $4 | $0.4 | $5 | $20 | $8 | $0.8 | $10 | $30 |")
        + _openai_table("Batch", "| gpt-5.6-sol | $2 | $0.2 | $2.5 | $10 | $4 | $0.4 | $5 | $15 |"),
    )

    assert rates == _PublishedRates(
        input=Decimal("0.004"),
        output=Decimal("0.02"),
        cached=Decimal("0.0004"),
        cache_write=Decimal("0.005"),
        long_input=Decimal("0.008"),
        long_output=Decimal("0.03"),
        long_cached=Decimal("0.0008"),
        long_cache_write=Decimal("0.01"),
        batch_input=Decimal("0.002"),
        batch_output=Decimal("0.01"),
        batch_cached=Decimal("0.0002"),
        batch_cache_write=Decimal("0.0025"),
        long_batch_input=Decimal("0.004"),
        long_batch_output=Decimal("0.015"),
        long_batch_cached=Decimal("0.0004"),
        long_batch_cache_write=Decimal("0.005"),
    )


def test_openai_pro_pricing_dashes_never_create_batch_rates() -> None:
    rates = _openai_rates(
        "gpt-5.5-pro",
        _openai_table("Standard", "| gpt-5.5-pro | $30 | - | - | $180 | $60 | - | - | $270 |")
        + _openai_table("Batch", "| gpt-5.5-pro | $15 | - | - | $90 | - | - | - | - |"),
    )
    assert rates.cached == rates.input == Decimal("0.03")
    assert rates.long_input == Decimal("0.06")
    assert rates.long_cache_write == Decimal("0.06")
    assert rates.batch_input is None
    assert rates.batch_output is None
    assert rates.long_batch_input is None
    assert rates.long_batch_output is None


def test_anthropic_parser_selects_exact_model_row_not_prefix_collision() -> None:
    parts = _visible_parts(
        """
        <p>The following table shows pricing for all Claude models:</p>
        <div>Claude Opus 4.8</div><div>$5 / MTok</div><div>$6.25 / MTok</div>
        <div>$10 / MTok</div><div>$0.50 / MTok</div><div>$25 / MTok</div>
        <div>Claude Opus 4 (legacy)</div><div>$15 / MTok</div><div>$18.75 / MTok</div>
        <div>$30 / MTok</div><div>$1.50 / MTok</div><div>$75 / MTok</div>
        <h2>Batch processing</h2>
        <p>The Batch API allows asynchronous processing with a 50% discount on both input and output tokens.</p>
        <div>Claude Opus 4 (legacy)</div><div>$7.50 / MTok</div><div>$37.50 / MTok</div>
        <p>These multipliers stack with other pricing modifiers, including the Batch API discount.</p>
        """
    )

    rates = _anthropic_rates(parts, "Claude Opus 4")

    assert rates == _PublishedRates(
        input=Decimal("0.015"),
        output=Decimal("0.075"),
        cached=Decimal("0.0015"),
        cache_write=Decimal("0.01875"),
        cache_write_1h=Decimal("0.03"),
        batch_input=Decimal("0.0075"),
        batch_output=Decimal("0.0375"),
        batch_cached=Decimal("0.00075"),
        batch_cache_write=Decimal("0.009375"),
        batch_cache_write_1h=Decimal("0.015"),
    )


def test_google_parser_proves_standard_and_long_context_tiers() -> None:
    parts = _visible_parts(
        """
        <h2>gemini-3.1-pro-preview</h2><h3>Standard</h3>
        <div>Input price (text, image, video)</div><div>$2.50</div><div>$5.00</div>
        <div>Output price (including thinking tokens)</div><div>$15.00</div><div>$22.50</div>
        <div>Context caching price</div><div>$0.25</div><div>$0.50</div><h3>Batch</h3>
        <div>Input price (text, image, video)</div><div>$1.25</div><div>$2.50</div>
        <div>Output price (including thinking tokens)</div><div>$7.50</div><div>$11.25</div>
        <div>Context caching price</div><div>Same as Standard</div><div>$0.25</div><div>$0.50</div>
        <h3>Flex</h3>
        """
    )

    rates = _google_rates(parts, "gemini-3.1-pro-preview")

    assert rates == _PublishedRates(
        input=Decimal("0.0025"),
        output=Decimal("0.015"),
        cached=Decimal("0.00025"),
        cache_write=Decimal("0.0025"),
        long_input=Decimal("0.005"),
        long_output=Decimal("0.0225"),
        long_cached=Decimal("0.0005"),
        long_cache_write=Decimal("0.005"),
        batch_input=Decimal("0.00125"),
        batch_output=Decimal("0.0075"),
        batch_cached=Decimal("0.00025"),
        long_batch_input=Decimal("0.0025"),
        long_batch_output=Decimal("0.01125"),
        long_batch_cached=Decimal("0.0005"),
    )


def test_xai_tts_parser_proves_price_and_character_unit() -> None:
    parts = _visible_parts(
        """
        <h2>Pricing</h2><table><tr><th>Details</th></tr>
        <tr><td><strong>Per 1M chars</strong></td><td>$15.00<!-- --> / 1M chars</td></tr>
        </table>
        """
    )

    assert _xai_tts_price(parts) == Decimal("15")


def test_xai_tts_parser_rejects_a_different_unit() -> None:
    with pytest.raises(ProviderPublishedPricingError, match="unit is not exactly"):
        _xai_tts_price(["Per 1M chars", "$15.00", "/ 1K chars"])


def test_xai_tts_parser_rejects_a_price_change() -> None:
    with pytest.raises(ProviderPublishedPricingError, match="published pricing changed"):
        _xai_tts_price(["Per 1M chars", "$16.00", "/ 1M chars"])


def test_verifier_rejects_any_published_rate_change() -> None:
    with pytest.raises(ProviderPublishedPricingError, match="published pricing changed"):
        _verify(
            "OpenAI",
            {
                "openai/gpt-5.5-pro": _PublishedRates(
                    input=Decimal("0.03"),
                    output=Decimal("0.181"),
                    cached=Decimal("0.03"),
                    cache_write=Decimal("0.03"),
                )
            },
        )


@pytest.mark.asyncio
async def test_refresh_reports_one_changed_provider_without_discarding_verified_sources(monkeypatch) -> None:
    client = SimpleNamespace(
        get=AsyncMock(
            side_effect=[
                SimpleNamespace(text="openai", raise_for_status=lambda: None),
                SimpleNamespace(text="anthropic", raise_for_status=lambda: None),
                SimpleNamespace(text="google", raise_for_status=lambda: None),
                SimpleNamespace(text="xai", raise_for_status=lambda: None),
            ]
        )
    )

    def openai_changed(*_args):
        raise ProviderPublishedPricingError("published pricing changed")

    monkeypatch.setattr(pricing_check, "_openai_rates", openai_changed)
    monkeypatch.setattr(pricing_check, "_anthropic_rates", lambda *_args: object())
    monkeypatch.setattr(pricing_check, "_google_rates", lambda *_args: object())
    monkeypatch.setattr(pricing_check, "_xai_tts_price", lambda *_args: Decimal("15"))
    monkeypatch.setattr(pricing_check, "_verify", lambda provider, _rates: f"sha256:{provider.lower()}")

    result = await pricing_check.verify_reviewed_provider_pricing(client)

    assert result.errors == {"openai": "published pricing changed"}
    assert result.versions["anthropic"] == "sha256:anthropic"
    assert result.versions["google"] == "sha256:google"
    assert result.versions["xai_tts"].startswith("sha256:")


@pytest.mark.asyncio
async def test_refresh_reports_one_unavailable_source_without_discarding_other_responses(monkeypatch) -> None:
    response = SimpleNamespace(text="pricing", raise_for_status=lambda: None)
    client = SimpleNamespace(
        get=AsyncMock(side_effect=[httpx.ConnectTimeout("openai timed out"), response, response, response])
    )
    monkeypatch.setattr(pricing_check, "_anthropic_rates", lambda *_args: object())
    monkeypatch.setattr(pricing_check, "_google_rates", lambda *_args: object())
    monkeypatch.setattr(pricing_check, "_xai_tts_price", lambda *_args: Decimal("15"))
    monkeypatch.setattr(pricing_check, "_verify", lambda provider, _rates: f"sha256:{provider.lower()}")

    result = await pricing_check.verify_reviewed_provider_pricing(client)

    assert result.errors == {"openai": "openai timed out"}
    assert set(result.versions) == {"anthropic", "google", "xai_tts"}
