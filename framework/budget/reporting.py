"""Rollup row shapes for budget usage reporting."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class BudgetRollupRow:
    rollup_schema: str
    dimensions: tuple[tuple[str, str], ...]
    total_cost_usd: Decimal
    embedding_cost_usd: Decimal
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    request_count: int


@dataclass(frozen=True, slots=True)
class BudgetLineageRollup:
    provider: str
    subject_type: str
    subject_id: str
    direct_cost_usd: Decimal
    descendant_cost_usd: Decimal
    direct_requests: int
    descendant_requests: int


__all__ = [
    "BudgetLineageRollup",
    "BudgetRollupRow",
]
