"""Thin wrappers around ddtrace that are no-ops when tracing is disabled."""

from __future__ import annotations

from collections.abc import Generator
import contextlib
from typing import Any

from config import environment as envvars
from framework.observability._noop import NOOP_SPAN

try:
    from ddtrace.trace import tracer as _dd_tracer
except ImportError:
    _dd_tracer = None

# Module-level tracer: either ddtrace.tracer or None.
_tracer: Any = None

if envvars.DD_TRACE_ENABLED.get("").lower() == "true" and _dd_tracer is not None:
    _tracer = _dd_tracer

_NOOP_SPAN = NOOP_SPAN


@contextlib.contextmanager
def start_span(
    name: str,
    service: str | None = None,
    resource: str | None = None,
    span_type: str | None = None,
    tags: dict[str, Any] | None = None,
) -> Generator[Any, None, None]:
    """Context manager wrapping ``ddtrace.tracer.trace()``.

    Returns a no-op context manager when tracing is disabled.
    """
    if _tracer is not None:
        with _tracer.trace(
            name,
            service=service,
            resource=resource,
            span_type=span_type,
        ) as span:
            if tags:
                span.set_tags(tags)
            yield span
    else:
        yield _NOOP_SPAN


def get_current_span() -> Any:
    """Return the active ddtrace span, or None."""
    if _tracer is not None:
        return _tracer.current_span()
    return None


def tag_span(key: str, value: Any) -> None:
    """Set a tag on the currently active span (no-op if no span)."""
    if _tracer is not None:
        span = _tracer.current_span()
        if span is not None:
            span.set_tag(key, value)


def is_tracing_enabled() -> bool:
    """Return True when ddtrace tracing is active."""
    return _tracer is not None
