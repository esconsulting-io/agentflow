"""Pricing behavior for model specs carrying tier and service-tier rate tables.

Pure-function tests: each test serves :mod:`framework.billing.pricing` a spec
derived from the code registry, so the math stays verifiable against known
numbers.
"""

from dataclasses import replace
from decimal import Decimal

import pytest

from framework.billing.pricing import PRICING_VERSION, compute_cost
from framework.llm.model_registry import get_code_model_spec
from tests.utils.known_usage_costs import (
    KNOWN_EXPECTED_QUERY_COSTS,
    KNOWN_PRICE_MODEL,
    KNOWN_TOTAL_COST_USD,
    KNOWN_TOTAL_INPUT_TOKENS,
    KNOWN_TOTAL_OUTPUT_TOKENS,
    KNOWN_USAGE_QUERIES,
    install_known_price_model,
    override_pricing_spec,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_known_priced_openai_queries_sum_to_expected_usage_cost(monkeypatch):
    """Known token counts and rates produce the exact costs shown in the Cost tab tests."""
    install_known_price_model(monkeypatch)
    breakdowns = [
        compute_cost(
            model_name=KNOWN_PRICE_MODEL,
            input_tokens=query["input_tokens"],
            output_tokens=query["output_tokens"],
        )
        for query in KNOWN_USAGE_QUERIES
    ]

    assert [breakdown["total_cost_usd"] for breakdown in breakdowns] == [
        Decimal(str(value)) for value in KNOWN_EXPECTED_QUERY_COSTS
    ]
    assert sum(query["input_tokens"] for query in KNOWN_USAGE_QUERIES) == KNOWN_TOTAL_INPUT_TOKENS
    assert sum(query["output_tokens"] for query in KNOWN_USAGE_QUERIES) == KNOWN_TOTAL_OUTPUT_TOKENS
    assert sum((breakdown["total_cost_usd"] for breakdown in breakdowns), Decimal(0)) == Decimal(
        str(KNOWN_TOTAL_COST_USD)
    )
    assert {breakdown["pricing_version"] for breakdown in breakdowns} == {PRICING_VERSION}


def test_compute_cost_stamps_code_pricing_version():
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=1_000_000,
        output_tokens=0,
    )
    assert result["input_cost_usd"] == Decimal("3")
    assert result["pricing_version"] == PRICING_VERSION
    assert result["pricing_basis"]["pricing_version"] == PRICING_VERSION
    assert result["pricing_basis"]["pricing_source"] == "code"


def test_overlaid_long_context_tier_drives_rate_switch(monkeypatch):
    code_spec = get_code_model_spec("xai/grok-3")
    overlaid = replace(
        code_spec,
        long_context_token_threshold=128000,
        long_context_cost_per_1k_tokens={"input": 0.006, "output": 0.03, "cached": 0.0015, "cache_write": 0.006},
    )
    override_pricing_spec(monkeypatch, "xai/grok-3", overlaid)
    result = compute_cost(model_name="xai/grok-3", input_tokens=200_000, output_tokens=0)
    # 200k input tokens exceed the overlaid 128k threshold -> tier input rate.
    assert result["input_cost_usd"] == Decimal("1.2")
    assert result["pricing_basis"]["rate_tier"] == "long_context"


def test_overlaid_service_tier_table_drives_pricing(monkeypatch):
    code_spec = get_code_model_spec("openai/gpt-5.4-mini")
    overlaid = replace(
        code_spec,
        service_tier_cost_per_1k_tokens={
            "priority": {"input": 0.002, "output": 0.012, "cached": 0.0002, "cache_write": 0.002}
        },
    )
    override_pricing_spec(monkeypatch, "openai/gpt-5.4-mini", overlaid)
    result = compute_cost(
        model_name="openai/gpt-5.4-mini",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cached_tokens=1_000_000,
        service_tier="priority",
    )
    assert result["input_cost_usd"] == Decimal("2")
    assert result["output_cost_usd"] == Decimal("12")
    assert result["cached_cost_usd"] == Decimal("0.2")
    assert result["pricing_basis"]["service_tier_pricing"] == "catalog_service_tier"


def test_openai_flex_catalog_table_drives_pricing(monkeypatch):
    code_spec = get_code_model_spec("openai/gpt-5.4-mini")
    overlaid = replace(
        code_spec,
        service_tier_cost_per_1k_tokens={
            "flex": {"input": 0.000375, "output": 0.00225, "cached": 0.0000375, "cache_write": 0.000375}
        },
    )
    override_pricing_spec(monkeypatch, "openai/gpt-5.4-mini", overlaid)
    result = compute_cost(
        model_name="openai/gpt-5.4-mini",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cached_tokens=1_000_000,
        service_tier="flex",
    )
    assert result["input_cost_usd"] == Decimal("0.375")
    assert result["output_cost_usd"] == Decimal("2.25")
    assert result["cached_cost_usd"] == Decimal("0.0375")
    assert result["pricing_basis"]["service_tier_pricing"] == "catalog_service_tier"


@pytest.mark.parametrize("service_tier", ["flex", "priority", "batch"])
def test_short_context_only_service_tier_table_fails_closed_above_the_threshold(monkeypatch, service_tier):
    """A tier table priced only for short context has no published long-context price to charge."""
    code_spec = get_code_model_spec("openai/gpt-5.5")
    overlaid = replace(
        code_spec,
        service_tier_cost_per_1k_tokens={
            service_tier: {
                "input": Decimal("0.0025"),
                "output": Decimal("0.015"),
                "cached": Decimal("0.00025"),
                "cache_write": None,
            }
        },
        long_context_service_tier_cost_per_1k_tokens=None,
    )
    override_pricing_spec(monkeypatch, "openai/gpt-5.5", overlaid)

    with pytest.raises(KeyError, match=f"No published 'openai' '{service_tier}' long-context pricing"):
        compute_cost(
            model_name="openai/gpt-5.5",
            input_tokens=273_000,
            output_tokens=1_000,
            service_tier=service_tier,
        )


def test_google_overlaid_service_tier_table_drives_pricing(monkeypatch):
    code_spec = get_code_model_spec("gemini/gemini-3.1-pro-preview")
    overlaid = replace(
        code_spec,
        service_tier_cost_per_1k_tokens={
            "priority": {"input": 0.0025, "output": 0.02, "cached": 0.00025, "cache_write": 0.0025}
        },
    )
    override_pricing_spec(monkeypatch, "gemini/gemini-3.1-pro-preview", overlaid)
    result = compute_cost(
        model_name="gemini/gemini-3.1-pro-preview",
        input_tokens=1_000,
        output_tokens=1_000,
        cached_tokens=1_000,
        service_tier="priority",
    )
    assert result["input_cost_usd"] == Decimal("0.0025")
    assert result["output_cost_usd"] == Decimal("0.02")
    assert result["cached_cost_usd"] == Decimal("0.00025")
    assert result["pricing_basis"]["service_tier_pricing"] == "catalog_service_tier"
