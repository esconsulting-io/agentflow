"""DogStatsD client singleton for custom metrics emission."""

from __future__ import annotations

import contextlib
from functools import cache
import os
from typing import Any

from framework.context.tool_context import get_tenant_id


class MetricsClient:
    """Singleton wrapper around DogStatsD.

    All public methods are no-ops when DD_TRACE_ENABLED is not ``"true"``
    or when DogStatsD cannot be imported.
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

    def increment(
        self, metric: str, value: int = 1, tags: list[str] | None = None, *, include_tenant: bool = True
    ) -> None:
        if self._enabled and self._statsd is not None:
            self._statsd.increment(metric, value, tags=self._with_tenant_tag(tags) if include_tenant else tags)

    def histogram(
        self, metric: str, value: float, tags: list[str] | None = None, *, include_tenant: bool = True
    ) -> None:
        if self._enabled and self._statsd is not None:
            self._statsd.histogram(metric, value, tags=self._with_tenant_tag(tags) if include_tenant else tags)

    def gauge(self, metric: str, value: float, tags: list[str] | None = None, *, include_tenant: bool = True) -> None:
        if self._enabled and self._statsd is not None:
            self._statsd.gauge(metric, value, tags=self._with_tenant_tag(tags) if include_tenant else tags)

    def _with_tenant_tag(self, tags: list[str] | None) -> list[str] | None:
        tenant_id = get_tenant_id()
        if not tenant_id:
            return tags
        tenant_tag = f"tenant:{tenant_id}"
        if tags is None:
            return [tenant_tag]
        if any(tag.startswith("tenant:") for tag in tags):
            return tags
        return [*tags, tenant_tag]


def safe_increment(metric: str, tags: list[str] | None = None, *, include_tenant: bool = True) -> None:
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
        if include_tenant:
            MetricsClient.get().increment(metric, tags=tags)
        else:
            MetricsClient.get().increment(metric, tags=tags, include_tenant=False)


def safe_histogram(metric: str, value: float, tags: list[str] | None = None, *, include_tenant: bool = True) -> None:
    """Fire-and-forget histogram emission for hot-path latency timings."""
    with contextlib.suppress(Exception):
        if include_tenant:
            MetricsClient.get().histogram(metric, value, tags=tags)
        else:
            MetricsClient.get().histogram(metric, value, tags=tags, include_tenant=False)


def safe_gauge(metric: str, value: float, tags: list[str] | None = None, *, include_tenant: bool = True) -> None:
    """Fire-and-forget gauge emission for bounded process-level state."""
    with contextlib.suppress(Exception):
        if include_tenant:
            MetricsClient.get().gauge(metric, value, tags=tags)
        else:
            MetricsClient.get().gauge(metric, value, tags=tags, include_tenant=False)


@cache
def _cached_metrics_client() -> MetricsClient:
    """Process-wide ``MetricsClient`` factory.

    Tests can call ``_cached_metrics_client.cache_clear()`` for isolation
    — same surface as the other ``@cache``-d singletons in this PR.
    """
    return MetricsClient()
