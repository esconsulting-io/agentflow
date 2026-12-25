"""Regression tests for ``framework.observability.tracing.start_span``.

The wrapper applies caller-supplied ``tags`` to the active ddtrace span. The
implementation delegates to ``Span.set_tags`` (a built-in ddtrace API that
accepts a dict) instead of looping with ``set_tag``. These tests pin the
contract:

- When tracing is enabled, the dict reaches the underlying span via
  ``set_tags`` so every key the caller passed is visible on the span.
- When ``tags`` is ``None`` or empty, ``set_tags`` is not invoked.
- When tracing is disabled, the wrapper yields the no-op span and never
  touches a real ddtrace API.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from agentflow_core.observability import tracing
from agentflow_core.observability._noop import NOOP_SPAN


class _RecordingSpan:
    """Minimal stand-in that records every ``set_tag``/``set_tags`` call."""

    def __init__(self) -> None:
        self.tags: dict[str, Any] = {}
        self.set_tags_calls: list[dict[str, Any]] = []
        self.set_tag_calls: list[tuple[str, Any]] = []

    def set_tag(self, key: str, value: Any) -> None:
        self.set_tag_calls.append((key, value))
        self.tags[key] = value

    def set_tags(self, tags: dict[str, Any]) -> None:
        self.set_tags_calls.append(dict(tags))
        self.tags.update(tags)


class _RecordingTracer:
    """Stand-in for ``ddtrace.tracer`` that yields a recording span."""

    def __init__(self) -> None:
        self.span = _RecordingSpan()
        self.trace_calls: list[dict[str, Any]] = []

    def trace(self, name: str, **kwargs: Any) -> _RecordingTracer:
        self.trace_calls.append({"name": name, **kwargs})
        return self

    def __enter__(self) -> _RecordingSpan:
        return self.span

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:  # noqa: ARG002
        return None


@pytest.fixture
def recording_tracer(monkeypatch: pytest.MonkeyPatch) -> _RecordingTracer:
    tracer = _RecordingTracer()
    monkeypatch.setattr(tracing, "observability_backend", lambda: SimpleNamespace(tracer=tracer))
    return tracer


def test_start_span_applies_tags_via_set_tags(recording_tracer: _RecordingTracer) -> None:
    """All caller-supplied tags reach the span as a single ``set_tags`` call."""
    tags = {"tenant": "acme", "agent": "MainAgent", "depth": 3}

    with tracing.start_span("agent.run", tags=tags) as span:
        assert span is recording_tracer.span

    assert recording_tracer.span.set_tags_calls == [tags]
    # Per-key set_tag must NOT be used as the loop fallback — that would
    # signal the wrapper regressed back to the manual loop.
    assert recording_tracer.span.set_tag_calls == []
    assert recording_tracer.span.tags == tags


def test_start_span_passes_trace_args(recording_tracer: _RecordingTracer) -> None:
    """The wrapper forwards ``service``/``resource``/``span_type`` to ``tracer.trace``."""
    with tracing.start_span(
        "agent.run",
        service="agentflow",
        resource="MainAgent",
        span_type="custom",
        tags={"k": "v"},
    ):
        pass

    assert recording_tracer.trace_calls == [
        {
            "name": "agent.run",
            "service": "agentflow",
            "resource": "MainAgent",
            "span_type": "custom",
        }
    ]


def test_start_span_skips_set_tags_when_tags_empty(recording_tracer: _RecordingTracer) -> None:
    """An empty/None ``tags`` argument must not trigger a ``set_tags`` call."""
    with tracing.start_span("agent.run"):
        pass
    with tracing.start_span("agent.run", tags=None):
        pass
    with tracing.start_span("agent.run", tags={}):
        pass

    assert recording_tracer.span.set_tags_calls == []
    assert recording_tracer.span.set_tag_calls == []


def test_start_span_yields_noop_when_tracer_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """With tracing disabled the wrapper yields the shared no-op span."""
    monkeypatch.setattr(tracing, "observability_backend", lambda: SimpleNamespace(tracer=None))

    with tracing.start_span("agent.run", tags={"k": "v"}) as span:
        assert span is NOOP_SPAN
