"""Shared deterministic usage-cost fixtures for billing and Cost dashboard tests."""

from __future__ import annotations

from dataclasses import replace

from framework.llm.model_registry import get_code_model_spec, set_spec_overrides

KNOWN_PRICE_MODEL = "openai/gpt-5.4-mini"
KNOWN_PRICE_SNAPSHOT_ID = "usage-summary-known-prices:v1"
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


def install_known_price_model() -> None:
    """Overlay one OpenAI model with tiny obvious rates for exact math tests."""
    code_spec = get_code_model_spec(KNOWN_PRICE_MODEL)
    set_spec_overrides(
        {
            KNOWN_PRICE_MODEL: replace(
                code_spec,
                cost_per_1k_tokens=KNOWN_PRICE_RATES,
            )
        },
        snapshot_id=KNOWN_PRICE_SNAPSHOT_ID,
    )
