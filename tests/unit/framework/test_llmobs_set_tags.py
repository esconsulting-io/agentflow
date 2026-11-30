"""Regression tests for ``framework.observability.llmobs`` span annotations.

The fallback path (when ``ddtrace.llmobs.LLMObs.annotate`` is unavailable or
raises) applies ``metadata`` and ``tags`` to the underlying span. The
implementation merges them — ``metadata`` keys are namespaced with a
``metadata.`` prefix, ``tags`` keys are passed through untouched — and emits
them in a single ``Span.set_tags(dict)`` call rather than looping with
``set_tag``. These tests pin that contract:

- ``set_tags`` is invoked exactly once with the merged dict.
- The ``metadata.`` prefix is applied to every metadata key and never to the
  caller's ``tags`` keys.
- Empty/None ``metadata``/``tags``/``metrics`` paths skip the span calls.
- Native ddtrace serialization derives ``status=error`` from ``span.error``
  across every supported LLMObs export mode.
"""

from __future__ import annotations

from typing import Any

import pytest

from framework.observability import llmobs
from framework.observability._noop import NoOpSpan


class _RecordingSpan:
    """Minimal stand-in that records ``set_tag``/``set_tags``/``set_metric`` calls."""

    def __init__(self) -> None:
        self.tags: dict[str, Any] = {}
        self.metrics: dict[str, float] = {}
        self.set_tags_calls: list[dict[str, Any]] = []
        self.set_tag_calls: list[tuple[str, Any]] = []
        self.set_metric_calls: list[tuple[str, float]] = []

    def set_tag(self, key: str, value: Any) -> None:
        self.set_tag_calls.append((key, value))
        self.tags[key] = value

    def set_tags(self, tags: dict[str, Any]) -> None:
        self.set_tags_calls.append(dict(tags))
        self.tags.update(tags)

    def set_metric(self, key: str, value: float) -> None:
        self.set_metric_calls.append((key, value))
        self.metrics[key] = value


@pytest.fixture
def disabled_llmobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the fallback path: ``_load_llmobs`` returns ``None``.

    Pins both the cached module-level handle and the loader so any future
    re-enablement during the test still returns ``None``.
    """
    monkeypatch.setattr(llmobs, "_LLMOBS", None)
    monkeypatch.setattr(llmobs, "_LLMOBS_LOAD_ERROR", RuntimeError("disabled-for-test"))
    monkeypatch.setattr(llmobs, "_load_llmobs", lambda: None)


@pytest.mark.parametrize("capture", [False, True])
def test_span_capture_policy_covers_creation_and_later_annotations(monkeypatch, capture):
    from contextlib import nullcontext
    from unittest.mock import Mock

    from config.settings import settings

    exporter = Mock()
    span = _RecordingSpan()
    exporter.tool.return_value = nullcontext(span)
    monkeypatch.setattr(llmobs, "_load_llmobs", lambda: exporter)
    monkeypatch.setattr(settings, "DD_LLMOBS_CAPTURE_CONTENT", capture)

    handle = llmobs.start_llmobs_span("tool", name="example", input_data={"query": "private input"})
    handle.annotate(output_data={"token": "credential", "input_tokens": 9}, metrics={"duration_ms": 17})
    handle.close()

    exporter.tool.assert_called_once_with(name="example")
    start, end = [call.kwargs for call in exporter.annotate.call_args_list]
    assert start == ({"span": span, "input_data": {"query": "private input"}} if capture else {"span": span})
    expected = {"span": span, "metrics": {"duration_ms": 17}}
    if capture:
        expected["output_data"] = {"token": "[REDACTED]", "input_tokens": 9}
    assert end == expected


def test_annotate_merges_metadata_and_tags_into_single_set_tags_call(
    disabled_llmobs: None,
) -> None:
    """Caller-supplied ``metadata`` (prefixed) and ``tags`` reach the span as one merged dict."""
    span = _RecordingSpan()

    llmobs.annotate_llmobs_span(
        span=span,
        metadata={"foo": "bar", "count": 3},
        tags={"tenant_id": "acme", "user_id": "u-1"},
    )

    assert span.set_tags_calls == [
        {
            "metadata.foo": "bar",
            "metadata.count": 3,
            "tenant_id": "acme",
            "user_id": "u-1",
        }
    ]
    # Per-key set_tag must NOT be used — that would mean we regressed back
    # to the manual loop.
    assert span.set_tag_calls == []


def test_annotate_prefixes_only_metadata_keys(disabled_llmobs: None) -> None:
    """``metadata`` keys get ``metadata.`` prefix; ``tags`` keys do not."""
    span = _RecordingSpan()

    llmobs.annotate_llmobs_span(
        span=span,
        metadata={"model": "gpt-test"},
        tags={"model": "agent-tag"},
    )

    # Both keys land — the prefix is what disambiguates them.
    assert span.set_tags_calls == [{"metadata.model": "gpt-test", "model": "agent-tag"}]


def test_annotate_with_only_metadata_calls_set_tags_once(disabled_llmobs: None) -> None:
    span = _RecordingSpan()

    llmobs.annotate_llmobs_span(span=span, metadata={"k": "v"})

    assert span.set_tags_calls == [{"metadata.k": "v"}]
    assert span.set_tag_calls == []


def test_annotate_with_only_tags_calls_set_tags_once(disabled_llmobs: None) -> None:
    span = _RecordingSpan()

    llmobs.annotate_llmobs_span(span=span, tags={"k": "v"})

    assert span.set_tags_calls == [{"k": "v"}]
    assert span.set_tag_calls == []


def test_annotate_skips_set_tags_when_metadata_and_tags_empty(disabled_llmobs: None) -> None:
    """Empty/None metadata + tags must not produce a ``set_tags`` call."""
    span = _RecordingSpan()

    llmobs.annotate_llmobs_span(span=span)
    llmobs.annotate_llmobs_span(span=span, metadata=None, tags=None)
    llmobs.annotate_llmobs_span(span=span, metadata={}, tags={})

    assert span.set_tags_calls == []
    assert span.set_tag_calls == []


def test_annotate_emits_metrics_independently(disabled_llmobs: None) -> None:
    """Metrics flow to ``set_metric``; they share no path with ``set_tags``."""
    span = _RecordingSpan()

    llmobs.annotate_llmobs_span(
        span=span,
        tags={"k": "v"},
        metrics={"latency_ms": 12, "tokens": 7},
    )

    assert span.set_tags_calls == [{"k": "v"}]
    assert span.set_metric_calls == [("latency_ms", 12.0), ("tokens", 7.0)]


def test_annotate_returns_when_span_is_none(disabled_llmobs: None) -> None:
    """``span=None`` must short-circuit even when tags/metadata are supplied."""
    # No exception, no observable side effect.
    llmobs.annotate_llmobs_span(span=None, metadata={"k": "v"}, tags={"a": "b"})


def test_annotate_skips_set_tags_when_span_lacks_method(disabled_llmobs: None) -> None:
    """A span object without ``set_tags`` must be left untouched, not crashed on."""

    class _SpanWithoutSetTags:
        def __init__(self) -> None:
            self.set_metric_calls: list[tuple[str, float]] = []

        def set_metric(self, key: str, value: float) -> None:
            self.set_metric_calls.append((key, value))

    span = _SpanWithoutSetTags()

    # No AttributeError.
    llmobs.annotate_llmobs_span(span=span, tags={"k": "v"}, metrics={"latency": 1})

    assert span.set_metric_calls == [("latency", 1.0)]


def test_noop_span_exposes_set_tags(disabled_llmobs: None) -> None:
    """``NoOpSpan`` must expose ``set_tags`` so the fallback path applies tags
    rather than silently skipping them via the ``hasattr`` guard.
    """
    span = NoOpSpan()

    assert hasattr(span, "set_tags")
    # The no-op accepts the dict and returns None — same shape as real spans.
    assert span.set_tags({"metadata.k": "v", "tenant_id": "acme"}) is None

    # End-to-end: annotate routes through set_tags without raising.
    llmobs.annotate_llmobs_span(span=span, metadata={"k": "v"}, tags={"a": "b"})


@pytest.mark.parametrize("export_mode_name", ["LLMOBS_AGENT_PROXY", "LLMOBS_AGENTLESS", "APM_AGENTLESS", "APM_AGENT"])
def test_mark_error_uses_native_ddtrace_status_and_redacted_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    export_mode_name: str,
) -> None:
    """A failed application terminal result must serialize as a native error.

    The application reports many failures as terminal events/results, so
    ddtrace's context manager does not receive an exception to set ``span.error``.
    Exercise the installed SDK serializer directly to keep this contract at the
    actual export boundary rather than asserting only a helper call or status tag.
    """
    from ddtrace.llmobs import LLMObs
    from ddtrace.llmobs._constants import LLMObsExportMode
    from ddtrace.trace import Span

    span = Span("t01-tool", span_type="llm")
    span._set_struct_tag(
        "_llmobs",
        {
            "trace_id": "local",
            "meta": {"span": {"kind": "tool"}},
            "tags": {"status": "failed"},
        },
    )
    monkeypatch.setattr(LLMObs._instance, "_export_mode", LLMObsExportMode[export_mode_name])
    try:
        llmobs.mark_llmobs_span_error(
            span=span,
            error_type="ToolError",
            error_message="authorization=Bearer super-secret",
        )

        assert span.error == 1
        assert span.get_tag("error.type") == "ToolError"
        assert span.get_tag("error.message") == "authorization=[REDACTED]"

        instance = LLMObs._instance
        assert instance._prepare_llmobs_span_data(span, "tool")
        event = instance._llmobs_span_event(span)
        assert event is not None
        assert event["status"] == "error"
        assert "super-secret" not in str(event)
        if export_mode_name != "APM_AGENTLESS":
            assert event["meta"]["error"] == {
                "message": "authorization=[REDACTED]",
                "stack": "",
                "type": "ToolError",
            }
    finally:
        span.finish()
