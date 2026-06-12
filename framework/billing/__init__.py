"""Billing: per-call USD cost computation for LLM usage.

Rate data lives on ``framework.llm.model_registry.ModelSpec.cost_per_1k_tokens``
— the same source that feeds the ``/api/v1/models`` UI endpoint.
"""

from framework.billing.pricing import (
    PRICING_VERSION,
    CostBreakdown,
    compute_cost,
    get_pricing_version,
)

__all__ = [
    "PRICING_VERSION",
    "CostBreakdown",
    "compute_cost",
    "get_pricing_version",
]
