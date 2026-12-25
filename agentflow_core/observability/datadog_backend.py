"""The Datadog observability backend: the only Core module that imports ``ddtrace`` or ``datadog`` (OBS-3, C29).

It needs the optional extra: ``pip install 'agentflow-backend[datadog]'``. Importing this module without it raises
``ImportError``, and ``framework.observability.backend`` then runs with no backend. Datadog's own switches still
apply on top of AgentFlow's per-signal ones: metrics and traces need ``DD_TRACE_ENABLED=true``, and LLM traces need a
truthy ``DD_LLMOBS_ENABLED``.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Any, cast

from datadog.dogstatsd.base import DogStatsd
import ddtrace
from ddtrace.trace import tracer as _dd_tracer

from agentflow_core.config import environment as envvars
from agentflow_core.config.env_types import parse_bool
from agentflow_core.config.settings import settings
from agentflow_core.observability.backend import MetricsSink, ObservabilityBackend, Span, Tracer
from agentflow_core.observability.enhanced_logger import get_logger

_TRUE = frozenset({"1", "true", "yes", "on"})


class _DogStatsdSink:
    def __init__(self, statsd: DogStatsd) -> None:
        self._statsd = statsd

    def increment(self, metric: str, value: int, tags: list[str] | None) -> None:
        self._statsd.increment(metric, value, tags=tags)

    def histogram(self, metric: str, value: float, tags: list[str] | None) -> None:
        self._statsd.histogram(metric, value, tags=tags)

    def gauge(self, metric: str, value: float, tags: list[str] | None) -> None:
        self._statsd.gauge(metric, value, tags=tags)


class _DdTracer:
    def trace(
        self, name: str, *, service: str | None, resource: str | None, span_type: str | None
    ) -> AbstractContextManager[Span]:
        return cast(
            "AbstractContextManager[Span]",
            _dd_tracer.trace(name, service=service, resource=resource, span_type=span_type),
        )

    def current_span(self) -> Span | None:
        return cast("Span | None", _dd_tracer.current_span())


def current_span_fields() -> dict[str, str]:
    span = _dd_tracer.current_span()
    if not span:
        return {}
    return {
        "dd.trace_id": str(span.trace_id),
        "dd.span_id": str(span.span_id),
        "dd.service": ddtrace.config.service or "agentflow",
        "dd.env": ddtrace.config.env or "",
        "dd.version": ddtrace.config.version or "",
    }


def _load_llm_observability() -> tuple[Any | None, str | None]:
    try:
        from ddtrace.llmobs import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: optional ddtrace.llmobs component, loaded only when LLM traces are enabled
            LLMObs,
        )
    except (ImportError, ValueError, TypeError, RuntimeError) as error:  # pragma: no cover - environment dependent
        return None, f"ddtrace.llmobs unavailable ({type(error).__name__})"
    return LLMObs, None


def _enable_llm_observability(llmobs: Any) -> None:
    logger = get_logger()
    ml_app = envvars.DD_LLMOBS_ML_APP.get() or envvars.DD_SERVICE.get() or "agentflow"
    try:
        llmobs.enable(ml_app=ml_app)
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        logger.warning(
            "Failed to enable Datadog LLM Observability",
            event="llmobs.enable_failed",
            data={"error_type": type(error).__name__},
            exc_info=True,
        )
        return
    logger.info("Datadog LLM Observability enabled", event="llmobs.enabled", data={"ml_app": ml_app})


def build_backend(*, metrics: bool, traces: bool, log_correlation: bool, llm_traces: bool) -> ObservabilityBackend:
    """The Datadog backend with each signal on only where AgentFlow's switch and Datadog's own config both allow it."""
    apm = parse_bool("DD_TRACE_ENABLED", envvars.DD_TRACE_ENABLED.get("")) is True
    notes: list[str] = []
    sink: MetricsSink | None = None
    if metrics and apm:
        host = envvars.DD_AGENT_HOST.get("localhost")
        port = settings.DD_DOGSTATSD_PORT
        sink = _DogStatsdSink(DogStatsd(host=host, port=port, namespace="agentflow"))
    tracer: Tracer | None = _DdTracer() if traces and apm else None
    llmobs: Any | None = None
    if llm_traces and envvars.DD_LLMOBS_ENABLED.get("").strip().lower() in _TRUE:
        llmobs, note = _load_llm_observability()
        if note:
            notes.append(note)
    loaded_llmobs = llmobs
    return ObservabilityBackend(
        name="datadog",
        metrics=sink,
        tracer=tracer,
        log_correlation=current_span_fields if log_correlation else None,
        llm_observability=llmobs,
        start=(lambda: _enable_llm_observability(loaded_llmobs)) if loaded_llmobs is not None else None,
        notes=tuple(notes),
    )
