"""Observability module for DataDog APM tracing and custom metrics."""

from framework.observability.llmobs import (
    LLMObsSpanHandle,
    annotate_llmobs_span,
    annotation_context,
    build_input_data,
    build_llmobs_context_tags,
    build_metrics,
    build_output_data,
    build_prompt_metadata,
    finish_llm_span,
    mark_llmobs_span_error,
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

__all__ = [
    "LLMObsSpanHandle",
    "MetricsClient",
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
    "mark_llmobs_span_error",
    "sanitize_llmobs_value",
    "start_llm_span",
    "start_llmobs_span",
    "start_span",
    "tag_span",
]
