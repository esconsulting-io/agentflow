"""Vendor-neutral observability: typed signal interfaces, per-signal switches, and the active backend (OBS-3, C29).

Core code emits telemetry only through ``framework.observability`` (``metrics``, ``tracing``, ``llmobs`` and the log
formatter's trace correlation). Those modules ask this one for the active backend and never import a vendor package.
A backend supplies any subset of four signals:

- ``metrics``: counters, histograms and gauges (``MetricsSink``).
- ``traces``: spans (``Tracer`` / ``Span``).
- ``log_correlation``: the trace and span ids stamped onto each JSON log record.
- ``llm_traces``: LLM-call spans (the vendor's LLM observability object, used by ``framework.observability.llmobs``).

Selection, read once per process (``reset_observability_backend()`` clears it for tests):

- ``AGENTFLOW_OBSERVABILITY_BACKEND``: ``datadog`` (the default) or ``none``. A backend registered with
  ``register_observability_backend`` (from an extension) is selected by its name. ``datadog`` needs the optional
  ``agentflow-backend[datadog]`` extra; without it every signal is a no-op, and a warning names the missing extra
  when Datadog was asked for (``DD_TRACE_ENABLED=true`` or ``DD_LLMOBS_ENABLED``): ``start_observability()``
  returns it in ``notes`` and the lifespan logs ``observability.backend_unavailable``.
- One switch per signal, each on by default: ``AGENTFLOW_METRICS_ENABLED``, ``AGENTFLOW_TRACING_ENABLED``,
  ``AGENTFLOW_LOG_TRACE_CORRELATION_ENABLED`` and ``AGENTFLOW_LLM_TRACING_ENABLED``. ``false`` turns that signal off
  whatever the backend supports. A backend may still leave a signal off under its own configuration (Datadog emits
  metrics and traces only with ``DD_TRACE_ENABLED=true``, and LLM traces only with ``DD_LLMOBS_ENABLED``).

This module imports only the standard library and ``config.environment`` and never logs, so the log formatter can
import it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
import importlib
import sys
import threading
from typing import Any, Protocol

from agentflow_core.config import environment as envvars
from agentflow_core.config.env_types import parse_bool


class Signal(StrEnum):
    METRICS = "metrics"
    TRACES = "traces"
    LOG_CORRELATION = "log_correlation"
    LLM_TRACES = "llm_traces"


_SIGNAL_SWITCHES: Mapping[Signal, envvars.EnvVar] = {
    Signal.METRICS: envvars.AGENTFLOW_METRICS_ENABLED,
    Signal.TRACES: envvars.AGENTFLOW_TRACING_ENABLED,
    Signal.LOG_CORRELATION: envvars.AGENTFLOW_LOG_TRACE_CORRELATION_ENABLED,
    Signal.LLM_TRACES: envvars.AGENTFLOW_LLM_TRACING_ENABLED,
}
_FALSE = frozenset({"0", "false", "no", "off"})
_TRUE = frozenset({"1", "true", "yes", "on"})


class Span(Protocol):
    """The span surface Core uses. Vendor spans satisfy it structurally; ``NOOP_SPAN`` is the null object."""

    def set_tag(self, key: str, value: Any) -> None: ...
    def set_tags(self, tags: dict[str, Any]) -> None: ...
    def set_metric(self, key: str, value: float) -> None: ...
    def finish(self) -> None: ...


class Tracer(Protocol):
    def trace(
        self, name: str, *, service: str | None, resource: str | None, span_type: str | None
    ) -> AbstractContextManager[Span]: ...

    def current_span(self) -> Span | None: ...


class MetricsSink(Protocol):
    """Receives metrics whose tags are already ``key:value`` strings with bounded values (see ``metrics.py``)."""

    def increment(self, metric: str, value: int, tags: list[str] | None) -> None: ...
    def histogram(self, metric: str, value: float, tags: list[str] | None) -> None: ...
    def gauge(self, metric: str, value: float, tags: list[str] | None) -> None: ...


@dataclass(frozen=True, slots=True)
class ObservabilityBackend:
    """One vendor's implementation of the signals. Any field left ``None`` means the signal is off."""

    name: str
    metrics: MetricsSink | None = None
    tracer: Tracer | None = None
    log_correlation: Callable[[], dict[str, str]] | None = None
    # The vendor's LLM observability API object, already enabled. ``framework.observability.llmobs`` adapts it.
    llm_observability: Any | None = None
    # Starts exporters that must run before the first request (Datadog enables LLM Observability here). The lifespan
    # calls it once through ``start_observability()``.
    start: Callable[[], None] | None = None
    notes: tuple[str, ...] = field(default=())


NO_BACKEND = ObservabilityBackend(name="none")

# Factories build a backend on first use, so a vendor package is imported only when it is selected.
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by backend registration at startup
_FACTORIES: dict[str, Callable[[], ObservabilityBackend]] = {}
_active: ObservabilityBackend | None = None
_lock = threading.Lock()


def register_observability_backend(name: str, factory: Callable[[], ObservabilityBackend]) -> None:
    """Make ``AGENTFLOW_OBSERVABILITY_BACKEND=<name>`` select ``factory()``. Call before the first telemetry."""
    if name in {"none", "datadog"}:
        raise ValueError(f"observability backend name {name!r} is reserved")
    _FACTORIES[name] = factory


def signal_enabled(signal: Signal) -> bool:
    """The per-signal switch: on unless its variable is set to a false value."""
    raw = _SIGNAL_SWITCHES[signal].get("").strip().lower()
    if raw and raw not in _FALSE | _TRUE:
        raise ValueError(f"{_SIGNAL_SWITCHES[signal].name} must be true or false")
    return raw not in _FALSE


def _correlation_once_traced() -> dict[str, str]:
    """Log correlation while nothing has imported ``ddtrace``: without its tracer there is no span to name."""
    if not hasattr(sys.modules.get("ddtrace.trace"), "tracer"):
        return {}
    return importlib.import_module("agentflow_core.observability.datadog_backend").current_span_fields()


def _datadog_factory() -> ObservabilityBackend:
    switches = {signal: signal_enabled(signal) for signal in Signal}
    if not _datadog_requested():
        # Only log correlation can be on, for spans of a ``ddtrace`` that something else (``ddtrace-run``) loaded.
        # Importing it here would cost every process about 0.7 s of CPU at its first log line, to find no span.
        return ObservabilityBackend(
            name="datadog", log_correlation=_correlation_once_traced if switches[Signal.LOG_CORRELATION] else None
        )
    try:
        # By module path, not ``from framework.observability import``: that form reads the package attribute and would
        # ignore a missing extra once any caller had imported the module. The vendor backend loads only when selected.
        datadog_backend = importlib.import_module("agentflow_core.observability.datadog_backend")
    except ImportError as error:
        return ObservabilityBackend(name="none", notes=(f"datadog extra not installed ({error.name})",))
    return datadog_backend.build_backend(
        metrics=switches[Signal.METRICS],
        traces=switches[Signal.TRACES],
        log_correlation=switches[Signal.LOG_CORRELATION],
        llm_traces=switches[Signal.LLM_TRACES],
    )


def _datadog_requested() -> bool:
    return (
        parse_bool("DD_TRACE_ENABLED", envvars.DD_TRACE_ENABLED.get("")) is True
        or envvars.DD_LLMOBS_ENABLED.get("").strip().lower() in _TRUE
    )


def _build() -> ObservabilityBackend:
    name = envvars.AGENTFLOW_OBSERVABILITY_BACKEND.get("datadog").strip().lower() or "datadog"
    if name == "none":
        return NO_BACKEND
    if name == "datadog":
        return _datadog_factory()
    factory = _FACTORIES.get(name)
    if factory is None:
        raise ValueError(
            "AGENTFLOW_OBSERVABILITY_BACKEND is not a registered observability backend; the registered backends are "
            f"{', '.join(sorted({'none', 'datadog', *_FACTORIES}))}"
        )
    backend = factory()
    return ObservabilityBackend(
        name=backend.name,
        metrics=backend.metrics if signal_enabled(Signal.METRICS) else None,
        tracer=backend.tracer if signal_enabled(Signal.TRACES) else None,
        log_correlation=backend.log_correlation if signal_enabled(Signal.LOG_CORRELATION) else None,
        llm_observability=backend.llm_observability if signal_enabled(Signal.LLM_TRACES) else None,
        start=backend.start,
        notes=backend.notes,
    )


def observability_backend() -> ObservabilityBackend:
    """The process's backend, built once on first use."""
    # allow[ASYNC-3/module-global-state:process-singleton]: built under _lock; reset=reset_observability_backend
    global _active
    backend = _active
    if backend is not None:
        return backend
    with _lock:
        if _active is None:
            _active = _build()
        return _active


def start_observability() -> ObservabilityBackend:
    """Select the backend and start its exporters. The lifespan calls this once, before serving.

    The returned backend's ``notes`` say why a requested signal is off (e.g. the ``[datadog]`` extra is missing); the
    caller logs them. This module does not log: the log formatter imports it.
    """
    backend = observability_backend()
    if backend.start is not None:
        backend.start()
    return backend


def reset_observability_backend() -> None:
    """Forget the selected backend so the next use selects again (tests, and after changing the variables)."""
    # allow[ASYNC-3/module-global-state:process-singleton]: the reset hook itself; reset=reset_observability_backend
    global _active
    with _lock:
        _active = None


@contextmanager
def use_observability_backend(backend: ObservabilityBackend) -> Iterator[ObservabilityBackend]:
    """Install ``backend`` for the duration of the block (tests)."""
    # allow[ASYNC-3/module-global-state:process-singleton]: test override; reset=reset_observability_backend
    global _active
    with _lock:
        previous, _active = _active, backend
    try:
        yield backend
    finally:
        with _lock:
            _active = previous


__all__ = [
    "NO_BACKEND",
    "MetricsSink",
    "ObservabilityBackend",
    "Signal",
    "Span",
    "Tracer",
    "observability_backend",
    "register_observability_backend",
    "reset_observability_backend",
    "signal_enabled",
    "start_observability",
    "use_observability_backend",
]
