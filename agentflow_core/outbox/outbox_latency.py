"""Run-local latency accounting for persistence outbox enqueues."""

from __future__ import annotations

import time
from typing import Any

from agentflow_core.models.executable import ExecutionContext

OUTBOX_ENQUEUE_TIMINGS_METRIC = "outbox_enqueue_timings_ms"


def record_outbox_enqueue_duration_metric(
    context: ExecutionContext,
    *,
    handler_name: str,
    started_at: float,
) -> None:
    """Accumulate synchronous outbox enqueue time on the current run metrics."""
    duration_ms = round(max(0.0, time.perf_counter() - started_at) * 1000.0, 1)
    timings = context.get_custom_metrics().get(OUTBOX_ENQUEUE_TIMINGS_METRIC, {})
    if not isinstance(timings, dict):
        timings = {}
    total = _number_value(timings.get("total")) + duration_ms
    timings["total"] = round(total, 1)

    handler_total = _number_value(timings.get(handler_name)) + duration_ms
    timings[handler_name] = round(handler_total, 1)
    context.add_custom_metric(OUTBOX_ENQUEUE_TIMINGS_METRIC, timings)


def _number_value(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return max(0.0, float(value))
