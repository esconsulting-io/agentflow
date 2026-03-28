"""Observability module for DataDog APM tracing and custom metrics."""

from framework.observability.metrics import MetricsClient
from framework.observability.tracing import (
    get_current_span,
    is_tracing_enabled,
    start_span,
    tag_span,
)

__all__ = [
    "MetricsClient",
    "get_current_span",
    "is_tracing_enabled",
    "start_span",
    "tag_span",
]
