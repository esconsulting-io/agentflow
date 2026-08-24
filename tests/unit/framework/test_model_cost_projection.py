from __future__ import annotations

import pytest

from framework.llm.model_catalog import CatalogFacts, CatalogSnapshot
from framework.llm.model_cost_projection import (
    ModelCostProjectionInstaller,
    build_model_cost_projection,
)


def _facts(
    *,
    rates: dict[str, float] | None = None,
    long_context: dict[str, float] | None = None,
    service_tiers: dict[str, dict[str, float]] | None = None,
    long_context_service_tiers: dict[str, dict[str, float]] | None = None,
    threshold: int | None = 272_000,
) -> CatalogFacts:
    return CatalogFacts(
        cost_per_1k_tokens=rates
        or {
            "input": 0.005,
            "output": 0.03,
            "cached": 0.0005,
            "cache_write": 0.005,
        },
        long_context_token_threshold=threshold,
        long_context_cost_per_1k_tokens=long_context,
        service_tier_cost_per_1k_tokens=service_tiers,
        long_context_service_tier_cost_per_1k_tokens=long_context_service_tiers,
        context_window=1_050_000,
        max_tokens=128_000,
    )


def _snapshot(*, facts: dict[str, CatalogFacts]) -> CatalogSnapshot:
    return CatalogSnapshot(
        snapshot_id="catalog:2026-08-21",
        fetched_at="2026-08-21T12:00:00+00:00",
        facts=facts,
        provenance=dict.fromkeys(facts, "litellm:abc123"),
        source_versions={"litellm": "abc123"},
    )


def test_projection_converts_catalog_rates_and_representable_tiers() -> None:
    facts = _facts(
        long_context={
            "input": 0.01,
            "output": 0.045,
            "cached": 0.001,
            "cache_write": 0.01,
        },
        service_tiers={
            "batch": {"input": 0.0025, "output": 0.015, "cached": 0.00025, "cache_write": 0.0025},
            "flex": {"input": 0.003, "output": 0.018, "cached": 0.0003, "cache_write": 0.003},
            "priority": {"input": 0.0075, "output": 0.045, "cached": 0.00075, "cache_write": 0.0075},
        },
        long_context_service_tiers={
            "priority": {"input": 0.015, "output": 0.0675, "cached": 0.0015, "cache_write": 0.015}
        },
    )

    projection = build_model_cost_projection(_snapshot(facts={"openai/gpt-5.5": facts}))
    entry = projection.model_cost["openai/gpt-5.5"]

    assert entry["input_cost_per_token"] == pytest.approx(0.000005)
    assert entry["output_cost_per_token"] == pytest.approx(0.00003)
    assert entry["cache_read_input_token_cost"] == pytest.approx(0.0000005)
    assert entry["cache_creation_input_token_cost"] == pytest.approx(0.000005)
    assert entry["input_cost_per_token_above_272k_tokens"] == pytest.approx(0.00001)
    assert entry["output_cost_per_token_above_272k_tokens"] == pytest.approx(0.000045)
    assert entry["cache_read_input_token_cost_above_272k_tokens"] == pytest.approx(0.000001)
    assert entry["cache_creation_input_token_cost_above_272k_tokens"] == pytest.approx(0.00001)
    assert entry["input_cost_per_token_batches"] == pytest.approx(0.0000025)
    assert entry["output_cost_per_token_flex"] == pytest.approx(0.000018)
    assert entry["cache_read_input_token_cost_priority"] == pytest.approx(0.00000075)
    assert entry["output_cost_per_token_above_272k_tokens_priority"] == pytest.approx(0.0000675)
    assert entry["max_input_tokens"] == 1_050_000
    assert entry["max_output_tokens"] == 128_000
    assert entry["max_tokens"] == 128_000


def test_projection_preserves_canonical_identity_and_separates_metadata() -> None:
    model_id = "openrouter/openai/gpt-5.4-nano"
    projection = build_model_cost_projection(_snapshot(facts={model_id: _facts()}))

    assert set(projection.model_cost) == {model_id}
    assert "gpt-5.4-nano" not in projection.model_cost
    assert projection.metadata == {
        "snapshot_id": "catalog:2026-08-21",
        "fetched_at": "2026-08-21T12:00:00+00:00",
        "provenance": {model_id: "litellm:abc123"},
        "source_versions": {"litellm": "abc123"},
    }
    entry = projection.model_cost[model_id]
    assert entry["agentflow_cost_source"] == "published_rate"
    assert entry["agentflow_pricing_version"] == "catalog:2026-08-21"
    assert entry["agentflow_model_id"] == model_id
    assert entry["agentflow_source"] == "litellm:abc123"
    assert "snapshot_id" not in entry
    assert "provenance" not in entry
    assert entry["litellm_provider"] == "openrouter"
    assert entry["mode"] == "chat"


def test_projection_does_not_invent_missing_cache_or_long_context_rates() -> None:
    model_id = "openai/gpt-5.5"
    projection = build_model_cost_projection(
        _snapshot(
            facts={
                model_id: _facts(
                    rates={"input": 0.005, "output": 0.03},
                    long_context=None,
                    threshold=None,
                )
            }
        )
    )
    entry = projection.model_cost[model_id]

    assert entry["input_cost_per_token"] == pytest.approx(0.000005)
    assert entry["output_cost_per_token"] == pytest.approx(0.00003)
    assert "cache_read_input_token_cost" not in entry
    assert "cache_creation_input_token_cost" not in entry
    assert not any("above_" in key for key in entry)


def test_projection_skips_metadata_only_facts_without_removing_catalog_models() -> None:
    model_id = "openrouter/poolside/laguna-s-2.1"
    projection = build_model_cost_projection(_snapshot(facts={model_id: _facts(rates=None)}))

    assert projection.model_cost[model_id]["input_cost_per_token"] == pytest.approx(0.000005)

    metadata_only = CatalogFacts(
        cost_per_1k_tokens={},
        long_context_token_threshold=None,
        long_context_cost_per_1k_tokens=None,
        service_tier_cost_per_1k_tokens=None,
        long_context_service_tier_cost_per_1k_tokens=None,
        context_window=200_000,
        max_tokens=8_192,
    )
    metadata_only_projection = build_model_cost_projection(_snapshot(facts={model_id: metadata_only}))

    assert metadata_only_projection.model_cost == {}


def test_installer_isolates_canonical_keys_and_reconciles_owned_entries() -> None:
    existing_bare_entry = {"input_cost_per_token": 99.0}
    model_cost = {"gpt-5.5": existing_bare_entry}
    installer = ModelCostProjectionInstaller(model_cost)
    first = build_model_cost_projection(
        _snapshot(
            facts={
                "openai/gpt-5.5": _facts(),
                "anthropic/claude-sonnet-4-5-20250929": _facts(),
            }
        )
    )

    first_status = installer.install(first)

    assert model_cost["gpt-5.5"] == existing_bare_entry
    assert "openai/gpt-5.5" in model_cost
    assert "anthropic/claude-sonnet-4-5-20250929" in model_cost
    assert first_status.added_keys == (
        "anthropic/claude-sonnet-4-5-20250929",
        "openai/gpt-5.5",
    )
    assert first_status.managed_keys == first_status.added_keys

    second = build_model_cost_projection(
        _snapshot(
            facts={
                "openai/gpt-5.5": _facts(rates={"input": 0.01, "output": 0.06, "cached": 0.001, "cache_write": 0.01})
            }
        )
    )
    second_status = installer.install(second)

    assert model_cost["openai/gpt-5.5"]["input_cost_per_token"] == 0.00001
    assert "anthropic/claude-sonnet-4-5-20250929" not in model_cost
    assert second_status.replaced_keys == ("openai/gpt-5.5",)
    assert second_status.removed_keys == ("anthropic/claude-sonnet-4-5-20250929",)
    assert second_status.managed_keys == ("openai/gpt-5.5",)
    assert installer.status is second_status


def test_installer_preserves_an_external_mutation_of_an_owned_key() -> None:
    model_id = "openai/gpt-5.5"
    model_cost: dict[str, dict[str, object]] = {}
    installer = ModelCostProjectionInstaller(model_cost)
    projection = build_model_cost_projection(_snapshot(facts={model_id: _facts()}))
    installer.install(projection)
    model_cost[model_id]["external_override"] = True

    status = installer.install(build_model_cost_projection(_snapshot(facts={})))

    assert model_cost[model_id]["external_override"] is True
    assert status.conflicted_keys == (model_id,)
    assert status.removed_keys == ()


def test_installer_replaces_refreshes_and_restores_provider_entries() -> None:
    model_ids = (
        "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
        "gemini/gemini-3.1-pro-preview",
        "openrouter/poolside/laguna-s-2.1",
        "xai/grok-4",
    )
    original_entries = {
        model_id: {
            "input_cost_per_token": 9.9,
            "output_cost_per_token": 19.9,
            "litellm_provider": model_id.split("/", 1)[0],
            "original": model_id,
        }
        for model_id in model_ids
    }
    model_cost = {model_id: dict(payload) for model_id, payload in original_entries.items()}
    installer = ModelCostProjectionInstaller(model_cost)

    initial_status = installer.install(
        build_model_cost_projection(_snapshot(facts={model_id: _facts() for model_id in model_ids}))
    )

    assert initial_status.added_keys == ()
    assert initial_status.replaced_keys == model_ids
    assert initial_status.managed_keys == model_ids
    for model_id in model_ids:
        assert model_cost[model_id]["input_cost_per_token"] == pytest.approx(0.000005)
        assert "original" not in model_cost[model_id]

    refreshed_status = installer.install(
        build_model_cost_projection(
            _snapshot(
                facts={
                    model_id: _facts(rates={"input": 0.01, "output": 0.06, "cached": 0.001, "cache_write": 0.01})
                    for model_id in model_ids
                }
            )
        )
    )

    assert refreshed_status.replaced_keys == model_ids
    for model_id in model_ids:
        assert model_cost[model_id]["input_cost_per_token"] == pytest.approx(0.00001)

    cleared_status = installer.install(build_model_cost_projection(_snapshot(facts={})))

    assert cleared_status.removed_keys == model_ids
    assert model_cost == original_entries


def test_installer_preserves_external_mutation_after_replacing_existing_entry() -> None:
    model_id = "xai/grok-4"
    original_entry = {"input_cost_per_token": 9.9, "litellm_provider": "xai"}
    external_entry = {"input_cost_per_token": 8.8, "litellm_provider": "xai", "external": True}
    model_cost = {model_id: dict(original_entry)}
    installer = ModelCostProjectionInstaller(model_cost)
    projection = build_model_cost_projection(_snapshot(facts={model_id: _facts()}))
    installer.install(projection)
    model_cost[model_id] = dict(external_entry)

    first_conflict = installer.install(projection)
    repeated_conflict = installer.install(projection)
    cleared_status = installer.install(build_model_cost_projection(_snapshot(facts={})))
    reclaimed_status = installer.install(projection)
    restored_status = installer.install(build_model_cost_projection(_snapshot(facts={})))

    assert first_conflict.conflicted_keys == (model_id,)
    assert repeated_conflict.conflicted_keys == (model_id,)
    assert cleared_status.removed_keys == ()
    assert reclaimed_status.replaced_keys == (model_id,)
    assert restored_status.removed_keys == (model_id,)
    assert model_cost[model_id] == external_entry
