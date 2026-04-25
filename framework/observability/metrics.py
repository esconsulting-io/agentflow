"""DogStatsD client singleton for custom metrics emission."""

from __future__ import annotations

import contextlib
from functools import cache
import os
from typing import Any


class MetricsClient:
    """Singleton wrapper around DogStatsD.

    All public methods are no-ops when DD_TRACE_ENABLED is not ``"true"``
    or when the ``datadog`` package is not installed.
    """

    @classmethod
    def get(cls) -> MetricsClient:
        # Stacking ``@classmethod`` over ``@cache`` wraps a descriptor and
        # was deprecated in Python 3.11 (removed in 3.13); delegate to the
        # module-level cached factory instead so we match the same pattern
        # the other lazy singletons in this audit use.
        return _cached_metrics_client()

    def __init__(self) -> None:
        self._enabled = os.environ.get("DD_TRACE_ENABLED", "").lower() == "true"
        self._statsd: Any = None
        if self._enabled:
            try:
                from datadog.dogstatsd.base import DogStatsd

                host = os.environ.get("DD_AGENT_HOST", "localhost")
                port = int(os.environ.get("DD_DOGSTATSD_PORT", "8125"))
                self._statsd = DogStatsd(host=host, port=port, namespace="agentflow")
            except ImportError:
                self._enabled = False

    def increment(self, metric: str, value: int = 1, tags: list[str] | None = None) -> None:
        if self._enabled and self._statsd is not None:
            self._statsd.increment(metric, value, tags=tags)

    def histogram(self, metric: str, value: float, tags: list[str] | None = None) -> None:
        if self._enabled and self._statsd is not None:
            self._statsd.histogram(metric, value, tags=tags)

    def gauge(self, metric: str, value: float, tags: list[str] | None = None) -> None:
        if self._enabled and self._statsd is not None:
            self._statsd.gauge(metric, value, tags=tags)


def safe_increment(metric: str, tags: list[str] | None = None) -> None:
    """Fire-and-forget counter increment.

    Wraps the full ``MetricsClient`` lifecycle (import, singleton lookup,
    statsd call) in one try/except so hot-path callers can emit metrics
    without guarding against DogStatsD or ddtrace outages themselves.

    Use this at call sites where the metric is one line of telemetry in
    a critical request path. For bulk instrumentation inside a tight
    loop, import ``MetricsClient`` directly and amortize the singleton
    lookup.
    """
    with contextlib.suppress(Exception):
        MetricsClient.get().increment(metric, tags=tags)


@cache
def _cached_metrics_client() -> MetricsClient:
    """Process-wide ``MetricsClient`` factory.

    Tests can call ``_cached_metrics_client.cache_clear()`` for isolation
    — same surface as the other ``@cache``-d singletons in this PR.
    """
    return MetricsClient()
