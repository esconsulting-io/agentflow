"""Thin wrappers around ddtrace that are no-ops when ddtrace is absent or disabled."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Generator
from typing import Any

from framework.observability._noop import NOOP_SPAN

# Module-level tracer: either ddtrace.tracer or None.
_tracer: Any = None

try:
    from ddtrace.trace import tracer as _dd_tracer

    if os.environ.get("DD_TRACE_ENABLED", "").lower() == "true":
        _tracer = _dd_tracer
except ImportError:
    pass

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

    Returns a no-op context manager when ddtrace is unavailable or disabled.
    """
    if _tracer is not None:
        with _tracer.trace(
            name,
            service=service,
            resource=resource,
            span_type=span_type,
        ) as span:
            if tags:
                for key, value in tags.items():
                    span.set_tag(key, value)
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
