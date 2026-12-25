"""Exact usage-field parsing for LLM billing helpers."""

from __future__ import annotations

import litellm
import pytest

from agentflow_core.llm.usage_helpers import embedding_input_pricing, rerank_input_pricing, usage_details, usage_int


def test_usage_int_rejects_malformed_preferred_alias_even_when_later_alias_is_numeric() -> None:
    with pytest.raises(ValueError, match="input_tokens"):
        usage_int({"input_tokens": True, "prompt_tokens": 17}, "input_tokens", "prompt_tokens")
    with pytest.raises(ValueError, match="input_tokens"):
        usage_int({"input_tokens": "true", "prompt_tokens": 17}, "input_tokens", "prompt_tokens")
    assert usage_int({"input_tokens": None}, "input_tokens") == 0


def test_usage_details_rejects_present_non_object_detail_field() -> None:
    with pytest.raises(ValueError, match="prompt_tokens_details"):
        usage_details({"prompt_tokens_details": []}, "prompt_tokens_details", "input_tokens_details")


@pytest.mark.parametrize("value", [True, False, "true", "false", "", -1, 1.2])
def test_usage_int_rejects_malformed_values_without_numeric_alias(value) -> None:
    with pytest.raises(ValueError, match="Usage field"):
        usage_int({"input_tokens": value}, "input_tokens")


def test_litellm_unit_pricing_ignores_boolean_and_string_rates(monkeypatch) -> None:
    monkeypatch.setitem(
        litellm.model_cost,
        "boolean-embedding",
        {
            "input_cost_per_token": True,
            "input_cost_per_token_batches": "0.0001",
        },
    )
    monkeypatch.setitem(
        litellm.model_cost,
        "boolean-rerank",
        {
            "input_cost_per_token": False,
            "input_cost_per_query": "0.01",
            "input_cost_per_search_unit": "",
        },
    )

    assert embedding_input_pricing("boolean-embedding") is None
    assert rerank_input_pricing("boolean-rerank") is None


def test_litellm_projection_cannot_override_json_prices(monkeypatch) -> None:
    from decimal import Decimal

    from agentflow_core.llm.operation_catalog import OPERATION_CATALOG_DIGEST

    monkeypatch.setitem(
        litellm.model_cost,
        "openai/text-embedding-3-small",
        {"input_cost_per_token": 99, "agentflow_pricing_version": "untrusted"},
    )
    price = embedding_input_pricing("openai/text-embedding-3-small")
    assert price["rate"] == Decimal("0.00000002")
    assert price["pricing_version"] == OPERATION_CATALOG_DIGEST
    assert price["cost_source"] == "code_model_catalog"
    assert embedding_input_pricing("OPENAI/TEXT-EMBEDDING-3-SMALL") is None
    assert embedding_input_pricing("unreviewed/text-embedding-3-small") is None
    assert rerank_input_pricing("provider/projected-rerank") is None
