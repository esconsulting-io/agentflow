"""Per-stage latency summary for an agent call's execution-metrics row."""

from typing import Any

from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.outbox.outbox_latency import OUTBOX_ENQUEUE_TIMINGS_METRIC

logger = get_logger()


def _latency_stage_value_ms(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return round(max(0.0, float(value)), 1)


def build_latency_stage_summary_ms(custom_metrics: dict[str, Any]) -> dict[str, float]:
    stages: dict[str, float] = {}

    def add_stage(*, metric_key: str, prefix: str, name: Any, value: Any) -> None:
        if not isinstance(name, str) or not name:
            return
        duration_ms = _latency_stage_value_ms(value)
        if duration_ms is None:
            logger.warning(
                "Skipping invalid latency stage metric",
                event="agent.latency_stage_metric_invalid",
                data={"metric_key": metric_key, "stage": name, "value_type": type(value).__name__},
            )
            return
        stages[f"{prefix}.{name}"] = duration_ms

    preparation_timings = custom_metrics.get("chat_preparation_timings_ms")
    if isinstance(preparation_timings, dict):
        for name, value in preparation_timings.items():
            add_stage(
                metric_key="chat_preparation_timings_ms",
                prefix="chat_preparation",
                name=name,
                value=value,
            )

    latency_timings = custom_metrics.get("chat_latency_timings_ms")
    if isinstance(latency_timings, dict):
        for name, value in latency_timings.items():
            add_stage(
                metric_key="chat_latency_timings_ms",
                prefix="chat_latency",
                name=name,
                value=value,
            )

    trace_phase_timings = custom_metrics.get("agent_trace_phase_timings_ms")
    if isinstance(trace_phase_timings, dict):
        for name, value in trace_phase_timings.items():
            add_stage(
                metric_key="agent_trace_phase_timings_ms",
                prefix="agent_trace",
                name=name,
                value=value,
            )

    outbox_timings = custom_metrics.get(OUTBOX_ENQUEUE_TIMINGS_METRIC)
    if isinstance(outbox_timings, dict):
        for name, value in outbox_timings.items():
            add_stage(
                metric_key=OUTBOX_ENQUEUE_TIMINGS_METRIC,
                prefix="outbox.enqueue",
                name=name,
                value=value,
            )

    # Structured latency metrics reject bools rather than treating True/False
    # as 1/0; a boolean here means a caller violated the numeric metric
    # contract, not a legitimate zero/one-second duration.
    for metric_key, stage_name in (
        ("first_llm_first_chunk_seconds", "user_perceived.first_llm_first_chunk"),
        ("request_to_first_chunk_seconds", "user_perceived.ttft_total"),
    ):
        seconds = custom_metrics.get(metric_key)
        if not isinstance(seconds, bool) and isinstance(seconds, int | float):
            stages[stage_name] = round(max(0.0, float(seconds)) * 1000.0, 1)
        elif seconds is not None:
            logger.warning(
                "Skipping invalid latency stage metric",
                event="agent.latency_stage_metric_invalid",
                data={
                    "metric_key": metric_key,
                    "stage": stage_name,
                    "value_type": type(seconds).__name__,
                },
            )
    return stages
