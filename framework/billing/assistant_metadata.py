"""Assistant message metadata for the conversation timeline: token, cost and provider fields from run metrics."""

from __future__ import annotations

import re
from typing import Any

from framework.context_usage import public_context_usage_from_metrics
from framework.llm.model_registry import get_model_provider
from framework.logging.enhanced_logger import get_logger
from framework.observability.request_debug import DEBUG_CAPTURE_METRIC_KEY
from framework.utils.json_types import JsonObject

logger = get_logger()


_ASSISTANT_NUMERIC_METADATA_KEYS = (
    "primary_total_tokens",
    "primary_input_tokens",
    "primary_output_tokens",
    "primary_cache_read_tokens",
    "primary_cache_creation_tokens",
    "primary_total_cost_usd",
    "primary_input_cost_usd",
    "primary_output_cost_usd",
    "primary_cached_cost_usd",
    "primary_cache_write_cost_usd",
    "primary_context_window_size",
    "primary_context_usage_percentage",
)
_ASSISTANT_COST_METADATA_KEYS = frozenset(
    {
        "primary_total_cost_usd",
        "primary_input_cost_usd",
        "primary_output_cost_usd",
        "primary_cached_cost_usd",
        "primary_cache_write_cost_usd",
    }
)
_CANONICAL_COST_PATTERN = re.compile(r"^(?:0|[1-9]\d*)(?:\.\d+)?$")
_EXACT_COST_SOURCES = frozenset({"published_rate", "provider_reported_total"})


def _metric_number(metrics: dict[str, Any], key: str) -> int | float | None:
    value = metrics.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _metric_cost(metrics: dict[str, Any], key: str) -> str | None:
    value = metrics.get(key)
    if isinstance(value, str) and _CANONICAL_COST_PATTERN.fullmatch(value):
        return value
    return None


def _is_invalid_metric_number(key: str, value: Any) -> bool:
    if key in _ASSISTANT_COST_METADATA_KEYS:
        return _metric_cost({key: value}, key) is None and value is not None
    return value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)))


def _warn_invalid_metric_numbers(metrics: dict[str, Any], *, call_id: str | None) -> None:
    invalid_metrics = [
        {"metric_key": key, "metric_type": type(metrics[key]).__name__}
        for key in _ASSISTANT_NUMERIC_METADATA_KEYS
        if key in metrics and _is_invalid_metric_number(key, metrics[key])
    ]
    if not invalid_metrics:
        return
    logger.warning(
        "Timeline assistant metadata rejected non-numeric LLM metrics",
        event="timeline.assistant_metadata_metrics_invalid",
        data={
            "call_id": call_id,
            "metrics": invalid_metrics,
        },
    )


def _metric_string(metrics: dict[str, Any], key: str) -> str | None:
    value = metrics.get(key)
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped


def _metric_pricing_basis(metrics: dict[str, Any], *, call_id: str | None) -> dict[str, Any] | None:
    value = metrics.get("primary_pricing_basis")
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    logger.warning(
        "Timeline assistant metadata rejected invalid pricing basis",
        event="timeline.assistant_metadata_pricing_basis_invalid",
        data={"call_id": call_id, "metric_type": type(value).__name__},
    )
    return None


def _provider_for_assistant_metadata(metrics: dict[str, Any], model: Any, call_id: str | None) -> str | None:
    recorded_provider = _metric_string(metrics, "primary_provider")
    if recorded_provider:
        return recorded_provider
    if not isinstance(model, str) or not model:
        return None
    try:
        provider = get_model_provider(model, default=None)
    except Exception as exc:  # noqa: BLE001 - timeline hydration should not fail on registry lookup
        logger.warning(
            "Timeline assistant metadata provider lookup failed",
            event="timeline.assistant_metadata_provider_lookup_failed",
            data={"call_id": call_id, "model": model, "error": str(exc)},
            exc_info=True,
        )
        return None
    if provider:
        return provider
    if "/" in model:
        return model.split("/", 1)[0]
    logger.warning(
        "Timeline assistant metadata could not derive LLM provider",
        event="timeline.assistant_metadata_provider_missing",
        data={"call_id": call_id, "model": model},
    )
    return None


def build_assistant_metadata(
    metric: Any | None,
    call_id: str | None,
) -> JsonObject:
    """Build flat metadata dict for an assistant message.

    Uses only primary per-request values from custom_metrics (persisted during
    execution). Missing metric data is logged loudly so persistence/data-shape
    issues are visible and can be fixed at write-time.
    """
    if not metric:
        raise ValueError(f"Missing execution metric for assistant message metadata (call_id={call_id})")

    cm = getattr(metric, "custom_metrics", None) or {}
    model = _metric_string(cm, "primary_model")
    if model is None:
        raise ValueError(
            "Execution metric primary_model must be a non-empty string "
            f"(call_id={call_id} metric_id={getattr(metric, 'id', None)} "
            f"conversation_id={getattr(metric, 'conversation_id', None)})"
        )
    required_keys = (
        "primary_total_tokens",
        "primary_context_window_size",
        "primary_context_usage_percentage",
    )
    missing_keys = [k for k in required_keys if cm.get(k) is None]
    if missing_keys:
        raise ValueError(
            "Execution metric missing primary custom_metrics "
            f"{missing_keys} (call_id={call_id} metric_id={getattr(metric, 'id', None)} "
            f"conversation_id={getattr(metric, 'conversation_id', None)})"
        )

    _warn_invalid_metric_numbers(cm, call_id=call_id)

    pricing_basis = _metric_pricing_basis(cm, call_id=call_id)
    has_exact_cost = pricing_basis is not None and pricing_basis.get("cost_source") in _EXACT_COST_SOURCES
    total_cost = _metric_cost(cm, "primary_total_cost_usd") if has_exact_cost else None
    result = {
        "provider": _provider_for_assistant_metadata(cm, model, call_id),
        "model": model,
        "tokens": _metric_number(cm, "primary_total_tokens"),
        "input_tokens": _metric_number(cm, "primary_input_tokens"),
        "output_tokens": _metric_number(cm, "primary_output_tokens"),
        "cached_tokens": _metric_number(cm, "primary_cache_read_tokens"),
        "cache_write_tokens": _metric_number(cm, "primary_cache_creation_tokens"),
        "cost": total_cost,
        "total_cost_usd": total_cost,
        "input_cost_usd": _metric_cost(cm, "primary_input_cost_usd") if has_exact_cost else None,
        "output_cost_usd": _metric_cost(cm, "primary_output_cost_usd") if has_exact_cost else None,
        "cached_cost_usd": _metric_cost(cm, "primary_cached_cost_usd") if has_exact_cost else None,
        "cache_write_cost_usd": _metric_cost(cm, "primary_cache_write_cost_usd") if has_exact_cost else None,
        "duration": getattr(metric, "duration_ms", None),
        "context_window_size": _metric_number(cm, "primary_context_window_size"),
        "context_usage_percentage": _metric_number(cm, "primary_context_usage_percentage"),
    }
    for metric_key, metadata_key in (
        ("primary_requested_model", "requested_model"),
        ("primary_resolved_model", "resolved_model"),
    ):
        identity = _metric_string(cm, metric_key)
        if identity is not None:
            result[metadata_key] = identity
    context_usage = public_context_usage_from_metrics(cm)
    if context_usage is not None:
        result["context_usage"] = context_usage
    if cm.get(DEBUG_CAPTURE_METRIC_KEY) is True:
        result[DEBUG_CAPTURE_METRIC_KEY] = True
    reasoning = cm.get("primary_reasoning_effort")
    if reasoning is not None:
        result["reasoning_effort"] = reasoning
    if has_exact_cost:
        result["pricing_basis"] = pricing_basis
    return result
