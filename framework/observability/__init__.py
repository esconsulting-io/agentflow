"""Observability module for DataDog APM tracing, custom metrics, and ATIF trajectory capture."""

from framework.observability.llmobs import (
    LLMObsSpanHandle,
    annotate_llm_span,
    annotate_llmobs_span,
    annotation_context,
    build_input_data,
    build_llmobs_context_tags,
    build_metrics,
    build_output_data,
    build_prompt_metadata,
    finish_llm_span,
    sanitize_llmobs_value,
    start_llm_span,
    start_llmobs_span,
)
from framework.observability.metrics import MetricsClient
from framework.observability.tracing import (
    get_current_span,
    is_tracing_enabled,
    start_span,
    tag_span,
)
from framework.observability.trajectory import (
    AgentInfo,
    AgentTrajectory,
    ToolCallRecord,
    TrajectoryCollector,
    TrajectoryMetrics,
    TrajectoryMetricsExtra,
    TrajectoryStep,
)

__all__ = [
    "AgentInfo",
    "AgentTrajectory",
    "LLMObsSpanHandle",
    "MetricsClient",
    "ToolCallRecord",
    "TrajectoryCollector",
    "TrajectoryMetrics",
    "TrajectoryMetricsExtra",
    "TrajectoryStep",
    "annotate_llm_span",
    "annotate_llmobs_span",
    "annotation_context",
    "build_input_data",
    "build_llmobs_context_tags",
    "build_metrics",
    "build_output_data",
    "build_prompt_metadata",
    "finish_llm_span",
    "get_current_span",
    "is_tracing_enabled",
    "sanitize_llmobs_value",
    "start_llm_span",
    "start_llmobs_span",
    "start_span",
    "tag_span",
]
