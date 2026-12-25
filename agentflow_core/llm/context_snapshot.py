"""Count the outbound request using the active model's tokenizer and context window."""

from __future__ import annotations

from typing import Any

from agentflow_core.context_usage import (
    CONTEXT_USAGE_DETAIL_METRIC_KEY,
    CONTEXT_USAGE_SUMMARY_METRIC_KEY,
    measure_context_usage,
)
from agentflow_core.llm import usage_helpers
from agentflow_core.llm.model_registry import get_model_context_window


def attach_context_usage_snapshot(context: Any, snapshot: dict[str, Any]) -> None:
    """Attach a prebuilt context-usage snapshot to execution metrics."""
    context.add_custom_metric(CONTEXT_USAGE_SUMMARY_METRIC_KEY, snapshot["summary"])
    context.add_custom_metric(CONTEXT_USAGE_DETAIL_METRIC_KEY, snapshot["detail"])


def build_context_usage_snapshot(
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    model: str,
) -> dict[str, Any]:
    """Build per-category usage from the exact outbound request payload."""
    return measure_context_usage(
        messages=messages,
        tools=tools,
        model=model,
        count_tokens=lambda text: _count_tokens(model, text),
        model_window=get_model_context_window,
    )


def _count_tokens(model: str, text: str) -> int:
    try:
        tokens = usage_helpers.count_local_tokens(model=model, text=text)
    except Exception as exc:  # noqa: BLE001 - diagnostics should never block a response
        raise RuntimeError(f"Context usage token count failed for model={model}: {exc}") from exc
    if tokens > 0:
        return tokens
    raise RuntimeError(f"Context usage token count returned {tokens} for model={model}")
