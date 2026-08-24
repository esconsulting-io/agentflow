"""Pricing behavior under the model-catalog overlay.

Pure-function tests: overrides are installed directly via
``set_spec_overrides`` with rates derived from the code registry, so the
math stays verifiable against known numbers.
"""

from dataclasses import replace
from decimal import Decimal

import pytest

from framework.billing.pricing import PRICING_VERSION, compute_cost, get_pricing_version
from framework.llm.model_registry import (
    ModelSpec,
    clear_spec_overrides,
    get_code_model_spec,
    set_catalog_model_specs,
    set_spec_overrides,
)
from tests.utils.known_usage_costs import (
    KNOWN_EXPECTED_QUERY_COSTS,
    KNOWN_PRICE_MODEL,
    KNOWN_PRICE_SNAPSHOT_ID,
    KNOWN_TOTAL_COST_USD,
    KNOWN_TOTAL_INPUT_TOKENS,
    KNOWN_TOTAL_OUTPUT_TOKENS,
    KNOWN_USAGE_QUERIES,
    install_known_price_model,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_SNAPSHOT_ID = "litellm:deadbeefcafe"


def _install_sonnet_override() -> None:
    code_spec = get_code_model_spec("anthropic/claude-sonnet-4-5-20250929")
    overlaid = replace(
        code_spec,
        # Doubled input rate so catalog-vs-code is unambiguous in assertions.
        cost_per_1k_tokens={"input": 0.006, "output": 0.015, "cached": 0.0003, "cache_write": 0.00375},
    )
    set_spec_overrides({"anthropic/claude-sonnet-4-5-20250929": overlaid}, snapshot_id=_SNAPSHOT_ID)


def test_compute_cost_uses_overlaid_rates_and_stamps_snapshot_id():
    _install_sonnet_override()
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
    )
    assert result["input_cost_usd"] == Decimal("6")
    assert result["output_cost_usd"] == Decimal("15")
    assert result["pricing_version"] == _SNAPSHOT_ID
    assert result["pricing_basis"]["pricing_version"] == _SNAPSHOT_ID
    assert result["pricing_basis"]["pricing_source"] == "catalog"
    assert result["pricing_basis"]["rate_card_per_1k_usd"] == {
        "input": "0.006",
        "output": "0.015",
        "cached": "0.0003",
        "cache_write": "0.00375",
    }


def test_compute_cost_overlay_applies_to_bare_alias():
    _install_sonnet_override()
    result = compute_cost(
        model_name="claude-sonnet-4-5-20250929",
        input_tokens=1_000_000,
        output_tokens=0,
    )
    assert result["input_cost_usd"] == Decimal("6")
    assert result["pricing_basis"]["pricing_source"] == "catalog"


def test_compute_cost_catalog_discovered_model_stamps_snapshot_id():
    discovered_id = "openrouter/example/new-model"
    set_catalog_model_specs(
        overrides={},
        discovered={
            discovered_id: ModelSpec(
                "Example New Model",
                131072,
                "openrouter",
                cost_per_1k_tokens={"input": 0.001, "output": 0.002, "cached": 0.001, "cache_write": 0.001},
                supported_sampling_params=frozenset(),
                released_at="2026-07-04",
                catalog_source="openrouter",
            )
        },
        snapshot_id=_SNAPSHOT_ID,
    )

    with pytest.raises(KeyError):
        get_code_model_spec(discovered_id)
    result = compute_cost(
        model_name=discovered_id,
        input_tokens=1_000_000,
        output_tokens=1_000_000,
    )

    assert result["input_cost_usd"] == Decimal("1")
    assert result["output_cost_usd"] == Decimal("2")
    assert result["pricing_version"] == _SNAPSHOT_ID
    assert result["pricing_basis"]["pricing_version"] == _SNAPSHOT_ID
    assert result["pricing_basis"]["pricing_source"] == "catalog"


def test_compute_cost_overlay_applies_to_openai_snapshot_alias():
    code_spec = get_code_model_spec("openai/gpt-5.4-mini")
    overlaid = replace(
        code_spec,
        cost_per_1k_tokens={"input": 0.0015, "output": 0.0045, "cached": 0.000075, "cache_write": 0.0015},
    )
    set_spec_overrides({"openai/gpt-5.4-mini": overlaid}, snapshot_id=_SNAPSHOT_ID)
    result = compute_cost(
        model_name="gpt-5.4-mini-2026-03-17",
        input_tokens=1_000_000,
        output_tokens=0,
    )
    assert result["input_cost_usd"] == Decimal("1.5")
    assert result["pricing_version"] == _SNAPSHOT_ID
    assert result["pricing_basis"]["model_name"] == "openai/gpt-5.4-mini"


def test_known_priced_openai_queries_sum_to_expected_usage_cost():
    """Known token counts and rates produce the exact costs shown in the Cost tab tests."""
    install_known_price_model()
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
    assert {breakdown["pricing_version"] for breakdown in breakdowns} == {KNOWN_PRICE_SNAPSHOT_ID}


def test_pricing_version_is_per_model_not_snapshot_global():
    # Snapshot active, but xai/grok-3 carries no override: its rates come from
    # the code registry, so both pricing_source and pricing_version must reflect
    # the code basis. Stamping the snapshot id here would claim a repricing that
    # never touched this model and corrupt llm_usage_events auditability.
    _install_sonnet_override()
    result = compute_cost(model_name="xai/grok-3", input_tokens=1_000_000, output_tokens=0)
    assert result["input_cost_usd"] == Decimal("3")
    assert result["pricing_version"] == PRICING_VERSION
    assert result["pricing_basis"]["pricing_version"] == PRICING_VERSION
    assert result["pricing_basis"]["pricing_source"] == "code"


def test_pricing_version_tracks_basis_within_one_snapshot():
    # Within a single active snapshot, an overridden model carries the snapshot
    # id while a non-overridden model carries the code version — proving
    # pricing_version follows the per-model basis, not the global snapshot.
    _install_sonnet_override()
    overridden = compute_cost(model_name="anthropic/claude-sonnet-4-5-20250929", input_tokens=1_000, output_tokens=0)
    code_priced = compute_cost(model_name="xai/grok-3", input_tokens=1_000, output_tokens=0)
    assert overridden["pricing_version"] == _SNAPSHOT_ID
    assert code_priced["pricing_version"] == PRICING_VERSION


def test_compute_cost_falls_back_to_code_constant_without_snapshot():
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=1_000_000,
        output_tokens=0,
    )
    assert result["input_cost_usd"] == Decimal("3")
    assert result["pricing_version"] == PRICING_VERSION
    assert result["pricing_basis"]["pricing_version"] == PRICING_VERSION
    assert result["pricing_basis"]["pricing_source"] == "code"


def test_get_pricing_version_tracks_active_snapshot():
    assert get_pricing_version() == PRICING_VERSION
    _install_sonnet_override()
    assert get_pricing_version() == _SNAPSHOT_ID
    clear_spec_overrides()
    assert get_pricing_version() == PRICING_VERSION


def test_overlaid_long_context_tier_drives_rate_switch():
    code_spec = get_code_model_spec("xai/grok-3")
    overlaid = replace(
        code_spec,
        long_context_token_threshold=128000,
        long_context_cost_per_1k_tokens={"input": 0.006, "output": 0.03, "cached": 0.0015, "cache_write": 0.006},
    )
    set_spec_overrides({"xai/grok-3": overlaid}, snapshot_id=_SNAPSHOT_ID)
    result = compute_cost(model_name="xai/grok-3", input_tokens=200_000, output_tokens=0)
    # 200k input tokens exceed the overlaid 128k threshold -> tier input rate.
    assert result["input_cost_usd"] == Decimal("1.2")
    assert result["pricing_basis"]["rate_tier"] == "long_context"
    assert result["pricing_version"] == _SNAPSHOT_ID


def test_overlaid_service_tier_table_drives_pricing():
    code_spec = get_code_model_spec("openai/gpt-5.4-mini")
    overlaid = replace(
        code_spec,
        service_tier_cost_per_1k_tokens={
            "priority": {"input": 0.002, "output": 0.012, "cached": 0.0002, "cache_write": 0.002}
        },
    )
    set_spec_overrides({"openai/gpt-5.4-mini": overlaid}, snapshot_id=_SNAPSHOT_ID)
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
    assert result["pricing_version"] == _SNAPSHOT_ID


def test_openai_flex_catalog_table_drives_pricing():
    code_spec = get_code_model_spec("openai/gpt-5.4-mini")
    overlaid = replace(
        code_spec,
        service_tier_cost_per_1k_tokens={
            "flex": {"input": 0.000375, "output": 0.00225, "cached": 0.0000375, "cache_write": 0.000375}
        },
    )
    set_spec_overrides({"openai/gpt-5.4-mini": overlaid}, snapshot_id=_SNAPSHOT_ID)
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
    assert result["pricing_version"] == _SNAPSHOT_ID


def test_openai_flex_long_context_derives_the_published_short_context_discount():
    """A published short-context Flex discount carries to the long-context tier.

    LiteLLM routinely publishes only the short-context Flex/Batch keys. Deriving
    the missing long-context tier per bucket from the discount shape the source
    did publish beats both alternatives: refusing the call, and applying some
    global multiplier the source never stated. Flex here is half of standard, so
    each long-context bucket is half of its long-context standard rate.
    """
    code_spec = get_code_model_spec("openai/gpt-5.5")
    overlaid = replace(
        code_spec,
        service_tier_cost_per_1k_tokens={
            "flex": {
                "input": Decimal("0.0025"),
                "output": Decimal("0.015"),
                "cached": Decimal("0.00025"),
                "cache_write": None,
            }
        },
    )
    set_spec_overrides({"openai/gpt-5.5": overlaid}, snapshot_id=_SNAPSHOT_ID)

    result = compute_cost(
        model_name="openai/gpt-5.5",
        input_tokens=273_000,
        output_tokens=1_000,
        service_tier="flex",
    )

    assert result["pricing_basis"]["service_tier_pricing"] == "catalog_discount_derived_long_context"
    # Long-context standard input is 0.01/1k; the published Flex discount is 0.5x.
    assert result["input_cost_usd"] == Decimal("273000") * Decimal("0.005") / Decimal(1000)
    assert result["output_cost_usd"] == Decimal("1000") * Decimal("0.0225") / Decimal(1000)


def test_derived_long_context_tier_leaves_an_unpublished_bucket_unpublished():
    """A discount on a rate the provider never published is not a rate."""
    code_spec = get_code_model_spec("openai/gpt-5.5")
    overlaid = replace(
        code_spec,
        service_tier_cost_per_1k_tokens={
            "flex": {
                "input": Decimal("0.0025"),
                "output": Decimal("0.015"),
                "cached": Decimal("0.00025"),
                "cache_write": None,
            }
        },
    )
    set_spec_overrides({"openai/gpt-5.5": overlaid}, snapshot_id=_SNAPSHOT_ID)

    result = compute_cost(
        model_name="openai/gpt-5.5",
        input_tokens=273_000,
        output_tokens=1_000,
        service_tier="flex",
    )

    assert result["pricing_basis"]["rate_card_per_1k_usd"]["cache_write"] is None


def test_undiscounted_service_tier_without_a_long_context_table_still_fails_closed():
    """Only flex/batch have a published discount shape to derive from.

    ``priority`` is a premium tier with no such shape, so an unpriced
    long-context priority call has nothing honest to charge and must raise
    rather than bill the standard rate.
    """
    code_spec = get_code_model_spec("openai/gpt-5.5")
    overlaid = replace(
        code_spec,
        service_tier_cost_per_1k_tokens={
            "priority": {
                "input": Decimal("0.01"),
                "output": Decimal("0.06"),
                "cached": Decimal("0.001"),
                "cache_write": None,
            }
        },
    )
    set_spec_overrides({"openai/gpt-5.5": overlaid}, snapshot_id=_SNAPSHOT_ID)

    with pytest.raises(KeyError, match="No published OpenAI 'priority' long-context pricing"):
        compute_cost(
            model_name="openai/gpt-5.5",
            input_tokens=273_000,
            output_tokens=1_000,
            service_tier="priority",
        )


def test_google_overlaid_service_tier_table_drives_pricing():
    code_spec = get_code_model_spec("gemini/gemini-2.5-pro")
    overlaid = replace(
        code_spec,
        service_tier_cost_per_1k_tokens={
            "priority": {"input": 0.0025, "output": 0.02, "cached": 0.00025, "cache_write": 0.0025}
        },
    )
    set_spec_overrides({"gemini/gemini-2.5-pro": overlaid}, snapshot_id=_SNAPSHOT_ID)
    result = compute_cost(
        model_name="gemini/gemini-2.5-pro",
        input_tokens=1_000,
        output_tokens=1_000,
        cached_tokens=1_000,
        service_tier="priority",
    )
    assert result["input_cost_usd"] == Decimal("0.0025")
    assert result["output_cost_usd"] == Decimal("0.02")
    assert result["cached_cost_usd"] == Decimal("0.00025")
    assert result["pricing_basis"]["pricing_source"] == "catalog"
    assert result["pricing_basis"]["service_tier_pricing"] == "catalog_service_tier"
    assert result["pricing_version"] == _SNAPSHOT_ID


def test_set_spec_overrides_rejects_unknown_canonical_id():
    with pytest.raises(ValueError, match="unknown canonical model ids"):
        set_spec_overrides(
            {"openai/not-a-model": get_code_model_spec("openai/gpt-5.5")},
            snapshot_id=_SNAPSHOT_ID,
        )
