"""Strict, code-owned prices for operations outside the chat ModelSpec catalog."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class OperationPrice:
    operation: str
    meter: str
    unit: str
    unit_size: Decimal
    unit_price: Decimal
    source: str


def load_operation_prices(path: Path) -> tuple[Mapping[str, OperationPrice], datetime, str]:
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict) or set(payload) != {"schema", "effective_from", "models"}:
        raise ValueError("Invalid operation catalog fields")
    if payload["schema"] != "agentflow.operation-prices.v1" or not isinstance(payload["models"], dict):
        raise ValueError("Invalid operation catalog schema")
    effective = datetime.fromisoformat(payload["effective_from"])
    if effective.tzinfo is None or effective.utcoffset() is None:
        raise ValueError("Operation catalog effective time requires a timezone")
    prices = {}
    for model, raw in payload["models"].items():
        if not isinstance(model, str) or "/" not in model or model != model.strip():
            raise ValueError("Operation model must be a provider-qualified ID")
        fields = {"operation", "meter", "unit", "unit_size", "unit_price", "source"}
        if not isinstance(raw, dict) or set(raw) != fields:
            raise ValueError(f"Incomplete operation price for {model}")
        if any(type(value) is not str or not value or value != value.strip() for value in raw.values()):
            raise ValueError("Operation prices require exact strings")
        supported = {
            ("embedding", "input_tokens", "token"),
            ("rerank", "input_tokens", "token"),
            ("rerank", "search_queries", "query"),
            ("tts", "input_characters", "character"),
        }
        if (raw["operation"], raw["meter"], raw["unit"]) not in supported:
            raise ValueError("Unsupported operation price dimension")
        size, price = Decimal(raw["unit_size"]), Decimal(raw["unit_price"])
        if not size.is_finite() or size <= 0 or not price.is_finite() or price < 0:
            raise ValueError("Invalid operation price amount")
        prices[model] = OperationPrice(**{**raw, "unit_size": size, "unit_price": price})
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return MappingProxyType(prices), effective, digest


OPERATION_PRICES, OPERATION_EFFECTIVE_FROM, OPERATION_CATALOG_DIGEST = load_operation_prices(
    Path(__file__).with_name("catalog") / "operations.json"
)

DEFAULT_RERANKER_MODEL = "cohere/rerank-v4.0-fast"
RERANK_MODEL_NAMES = {DEFAULT_RERANKER_MODEL: "Rerank 4 Fast"}
SUPPORTED_RERANK_MODEL_IDS = frozenset(
    model for model, price in OPERATION_PRICES.items() if price.operation == "rerank"
)
