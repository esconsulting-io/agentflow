"""Trace spans through the vendor-neutral backend; no-ops when the backend has no trace signal (OBS-3, C29)."""

from __future__ import annotations

from collections.abc import Generator
import contextlib
from typing import Any

from agentflow_core.observability._noop import NOOP_SPAN
from agentflow_core.observability.backend import Span, Tracer, observability_backend


def _tracer() -> Tracer | None:
    return observability_backend().tracer


@contextlib.contextmanager
def start_span(
    name: str,
    service: str | None = None,
    resource: str | None = None,
    span_type: str | None = None,
    tags: dict[str, Any] | None = None,
) -> Generator[Span, None, None]:
    """Open a span on the backend's tracer and apply ``tags``; yields ``NOOP_SPAN`` when tracing is off."""
    tracer = _tracer()
    if tracer is None:
        yield NOOP_SPAN
        return
    with tracer.trace(name, service=service, resource=resource, span_type=span_type) as span:
        if tags:
            span.set_tags(tags)
        yield span


def get_current_span() -> Span | None:
    """The active span, or None."""
    tracer = _tracer()
    return tracer.current_span() if tracer is not None else None


def tag_span(key: str, value: Any) -> None:
    """Set a tag on the currently active span (no-op if no span)."""
    span = get_current_span()
    if span is not None:
        span.set_tag(key, value)


def is_tracing_enabled() -> bool:
    """True when the backend emits trace spans."""
    return _tracer() is not None
