"""Observability module for DataDog APM tracing and custom metrics."""

from framework.observability.llmobs import (
    LLMObsSpanHandle,
    annotate_llm_span,
    annotation_context,
    build_input_data,
    build_metrics,
    build_output_data,
    build_prompt_metadata,
    finish_llm_span,
    start_llm_span,
)
from framework.observability.metrics import MetricsClient
from framework.observability.tracing import (
    get_current_span,
    is_tracing_enabled,
    start_span,
    tag_span,
)

__all__ = [
    "MetricsClient",
    "LLMObsSpanHandle",
    "annotate_llm_span",
    "annotation_context",
    "build_input_data",
    "build_metrics",
    "build_output_data",
    "build_prompt_metadata",
    "finish_llm_span",
    "get_current_span",
    "is_tracing_enabled",
    "start_llm_span",
    "start_span",
    "tag_span",
]
