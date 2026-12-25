"""Shared deterministic usage-cost fixtures for billing and Cost dashboard tests."""

from __future__ import annotations

from dataclasses import replace

import pytest

from agentflow_core.llm.billing import pricing
from agentflow_core.llm.model_registry import (
    ModelSpec,
    get_canonical_model_id,
    get_code_model_spec,
)

KNOWN_PRICE_MODEL = "openai/gpt-5.4-mini"
KNOWN_PRICE_RATES = {
    "input": 0.01,
    "output": 0.02,
    "cached": 0.001,
    "cache_write": 0.004,
}
KNOWN_USAGE_QUERIES = (
    {
        "query_id": "q1",
        "user_id": "auth0|alice",
        "agent_id": "usage_agent_main",
        "agent_name": "MainAgent",
        "input_tokens": 1_000,
        "output_tokens": 500,
    },
    {
        "query_id": "q2",
        "user_id": "auth0|alice",
        "agent_id": "usage_agent_research",
        "agent_name": "ResearchAgent",
        "input_tokens": 2_000,
        "output_tokens": 1_000,
    },
    {
        "query_id": "q3",
        "user_id": "auth0|bob",
        "agent_id": "usage_agent_main",
        "agent_name": "MainAgent",
        "input_tokens": 500,
        "output_tokens": 3_000,
    },
)
KNOWN_EXPECTED_QUERY_COSTS = (0.02, 0.04, 0.065)
KNOWN_TOTAL_INPUT_TOKENS = 3_500
KNOWN_TOTAL_OUTPUT_TOKENS = 4_500
KNOWN_TOTAL_TOKENS = 8_000
KNOWN_TOTAL_COST_USD = 0.125


def override_pricing_spec(monkeypatch: pytest.MonkeyPatch, model_id: str, spec: ModelSpec) -> None:
    """Serve ``spec`` to :mod:`framework.llm.billing.pricing` for ``model_id`` and its aliases."""
    code_lookup = pricing.get_model_spec
    monkeypatch.setattr(
        pricing,
        "get_model_spec",
        lambda model: spec if get_canonical_model_id(model) == model_id else code_lookup(model),
    )


def install_known_price_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Price one OpenAI model with tiny obvious rates for exact math tests."""
    override_pricing_spec(
        monkeypatch,
        KNOWN_PRICE_MODEL,
        replace(get_code_model_spec(KNOWN_PRICE_MODEL), cost_per_1k_tokens=KNOWN_PRICE_RATES),
    )
