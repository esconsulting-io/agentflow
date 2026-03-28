"""Thin wrappers around ddtrace that are no-ops when ddtrace is absent or disabled."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Generator
from typing import Any

# Module-level tracer: either ddtrace.tracer or None.
_tracer: Any = None

try:
    import ddtrace

    if os.environ.get("DD_TRACE_ENABLED", "").lower() == "true":
        _tracer = ddtrace.tracer
except ImportError:
    pass


class _NoOpSpan:
    """Minimal stand-in when tracing is unavailable."""

    trace_id: int = 0
    span_id: int = 0

    def set_tag(self, key: str, value: Any) -> None:
        pass

    def set_metric(self, key: str, value: float) -> None:
        pass

    def finish(self) -> None:
        pass

    def set_exc_info(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        pass


_NOOP_SPAN = _NoOpSpan()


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
