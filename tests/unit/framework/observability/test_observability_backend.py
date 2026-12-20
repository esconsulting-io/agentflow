"""The vendor-neutral observability backend: selection, per-signal switches, bounded tags, vendor confinement (C29)."""

from __future__ import annotations

import ast
from pathlib import Path
import sys
from unittest.mock import MagicMock

import pytest

from framework.observability import backend as backend_module
from framework.observability.backend import (
    ObservabilityBackend,
    Signal,
    observability_backend,
    register_observability_backend,
    reset_observability_backend,
    signal_enabled,
    start_observability,
)
from framework.observability.metrics import OVERFLOW_TAG_VALUE, _TagBounds

_REPO = Path(__file__).resolve().parents[4]
_SWITCHES = (
    "AGENTFLOW_OBSERVABILITY_BACKEND",
    "AGENTFLOW_METRICS_ENABLED",
    "AGENTFLOW_TRACING_ENABLED",
    "AGENTFLOW_LOG_TRACE_CORRELATION_ENABLED",
    "AGENTFLOW_LLM_TRACING_ENABLED",
    "DD_TRACE_ENABLED",
    "DD_LLMOBS_ENABLED",
)


@pytest.fixture(autouse=True)
def _fresh_backend(monkeypatch):
    for name in _SWITCHES:
        monkeypatch.delenv(name, raising=False)
    reset_observability_backend()
    yield
    reset_observability_backend()


def test_none_backend_turns_every_signal_off(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_OBSERVABILITY_BACKEND", "none")
    monkeypatch.setenv("DD_TRACE_ENABLED", "true")

    backend = observability_backend()

    assert (backend.name, backend.metrics, backend.tracer, backend.log_correlation) == ("none", None, None, None)


def test_datadog_signals_follow_both_switches(monkeypatch):
    monkeypatch.setenv("DD_TRACE_ENABLED", "true")
    monkeypatch.setenv("AGENTFLOW_METRICS_ENABLED", "false")

    backend = observability_backend()

    assert backend.name == "datadog"
    assert backend.metrics is None
    assert backend.tracer is not None
    assert backend.log_correlation is not None


def test_datadog_metrics_and_traces_need_its_own_switch():
    backend = observability_backend()

    assert (backend.name, backend.metrics, backend.tracer) == ("datadog", None, None)


def test_logs_name_the_span_of_a_tracer_datadog_was_not_asked_for():
    """``ddtrace-run`` without DD_TRACE_ENABLED traces on its own defaults; its spans still reach the log records."""
    from ddtrace.trace import tracer

    correlate = observability_backend().log_correlation
    assert correlate is not None
    assert correlate() == {}

    with tracer.trace("request") as span:
        fields = correlate()

    assert (fields["dd.trace_id"], fields["dd.span_id"]) == (str(span.trace_id), str(span.span_id))


def test_switch_values_are_exact(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_TRACING_ENABLED", "sometimes")

    with pytest.raises(ValueError, match="AGENTFLOW_TRACING_ENABLED"):
        signal_enabled(Signal.TRACES)


def test_missing_datadog_extra_degrades_to_no_backend_and_says_why(monkeypatch):
    monkeypatch.setenv("DD_TRACE_ENABLED", "true")
    monkeypatch.setitem(sys.modules, "framework.observability.datadog_backend", None)

    backend = start_observability()

    assert backend.name == "none" and backend.metrics is None and backend.tracer is None
    assert backend.notes and "datadog extra not installed" in backend.notes[0]


def test_missing_datadog_extra_is_silent_when_datadog_was_not_requested(monkeypatch):
    monkeypatch.setitem(sys.modules, "framework.observability.datadog_backend", None)

    assert observability_backend().notes == ()


def test_registered_backend_is_selected_and_switches_still_apply(monkeypatch):
    sink, tracer = MagicMock(), MagicMock()
    register_observability_backend(
        "recording", lambda: ObservabilityBackend(name="recording", metrics=sink, tracer=tracer)
    )
    monkeypatch.setenv("AGENTFLOW_OBSERVABILITY_BACKEND", "recording")
    monkeypatch.setenv("AGENTFLOW_TRACING_ENABLED", "false")
    try:
        backend = observability_backend()
    finally:
        backend_module._FACTORIES.pop("recording")

    assert (backend.name, backend.metrics, backend.tracer) == ("recording", sink, None)


def test_unknown_backend_name_is_rejected(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_OBSERVABILITY_BACKEND", "splunk")

    with pytest.raises(ValueError, match="AGENTFLOW_OBSERVABILITY_BACKEND is not a registered .* datadog, none"):
        observability_backend()


def test_llm_tracing_off_starts_nothing(monkeypatch):
    enable = MagicMock()
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", enable)

    backend = start_observability()

    assert backend.llm_observability is None and backend.start is None
    enable.assert_not_called()


def test_start_enables_datadog_llm_observability(monkeypatch):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "on")
    monkeypatch.setenv("DD_LLMOBS_ML_APP", "test-agentflow")
    enable = MagicMock()
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", enable)

    start_observability()

    enable.assert_called_once_with(ml_app="test-agentflow")


@pytest.mark.parametrize(
    "error",
    [
        ImportError("ddtrace unavailable"),
        OSError("Datadog transport unavailable"),
        RuntimeError("Datadog initialization failed"),
        ValueError("DD_API_KEY is required for agentless mode"),
    ],
)
def test_known_llm_observability_setup_failures_warn_without_escaping(monkeypatch, error):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "true")
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", MagicMock(side_effect=error))
    logger = MagicMock()
    monkeypatch.setattr("framework.observability.datadog_backend.get_logger", lambda: logger)

    start_observability()

    logger.warning.assert_called_once_with(
        "Failed to enable Datadog LLM Observability",
        event="llmobs.enable_failed",
        data={"error_type": type(error).__name__},
        exc_info=True,
    )


def test_unexpected_llm_observability_errors_surface(monkeypatch):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "true")
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", MagicMock(side_effect=TypeError("unexpected API misuse")))

    with pytest.raises(TypeError, match="unexpected API misuse"):
        start_observability()


def test_metric_tag_values_are_bounded_per_metric_and_key(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr("framework.observability.enhanced_logger.get_logger", lambda: logger)
    bounds = _TagBounds(max_values=2, max_keys=100)

    assert bounds.bound("m", ["route:a", "kind:x"]) == ["route:a", "kind:x"]
    assert bounds.bound("m", ["route:b"]) == ["route:b"]
    assert bounds.bound("m", ["route:c"]) == [f"route:{OVERFLOW_TAG_VALUE}"]
    assert bounds.bound("m", ["route:a"]) == ["route:a"]
    assert bounds.bound("other", ["route:c"]) == ["route:c"]
    assert bounds.bound("m", ["route:d"]) == [f"route:{OVERFLOW_TAG_VALUE}"]
    logger.warning.assert_called_once()
    assert logger.warning.call_args.kwargs["event"] == "telemetry.metric_tag_overflow"


def test_tracked_tag_keys_are_bounded_too(monkeypatch):
    monkeypatch.setattr("framework.observability.enhanced_logger.get_logger", MagicMock)
    bounds = _TagBounds(max_values=10, max_keys=1)

    assert bounds.bound("m", ["a:1"]) == ["a:1"]
    assert bounds.bound("m", ["b:1"]) == [f"b:{OVERFLOW_TAG_VALUE}"]


_VENDOR_PACKAGES = ("ddtrace", "datadog")


def _vendor_imports(path: Path) -> list[int]:
    source = path.read_text(encoding="utf-8")
    lines: list[int] = []
    if not any(vendor in source for vendor in _VENDOR_PACKAGES):
        return lines
    tree = ast.parse(source)
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
        if any(name.split(".")[0] in _VENDOR_PACKAGES for name in names):
            lines.append(node.lineno)
    return lines


def test_only_the_datadog_backend_imports_vendor_packages():
    """OBS-3: no Core module outside ``datadog_backend.py`` imports ``ddtrace`` or ``datadog``."""
    allowed = {"framework/observability/datadog_backend.py"}
    offenders = []
    for root in ("app", "framework", "tools", "agents", "config", "connection_providers"):
        for path in sorted((_REPO / root).rglob("*.py")):
            relative = path.relative_to(_REPO).as_posix()
            if relative not in allowed and (lines := _vendor_imports(path)):
                offenders.append(f"{relative}:{lines}")

    assert offenders == []
