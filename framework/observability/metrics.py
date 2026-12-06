"""DogStatsD client singleton for custom metrics emission."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from functools import cache
from itertools import count
from typing import Any

from config import environment as envvars
from framework.context.tool_context import get_tenant_id
from framework.logging import enhanced_logger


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
        self._enabled = envvars.DD_TRACE_ENABLED.get("").lower() == "true"
        self._statsd: Any = None
        if self._enabled:
            try:
                from datadog.dogstatsd.base import (  # noqa: PLC0415  # LAYER-1: statsd client loads only when DD_TRACE_ENABLED
                    DogStatsd,
                )

                host = envvars.DD_AGENT_HOST.get("localhost")
                port = int(envvars.DD_DOGSTATSD_PORT.get("8125"))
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


_TELEMETRY_FAILURE_COUNT = count(1)


@contextlib.contextmanager
def suppress_telemetry_errors(*, operation: str) -> Iterator[None]:
    """Count and sample failed optional instrumentation without recording payloads."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 — optional telemetry cannot interrupt the operation being measured.
        failures = next(_TELEMETRY_FAILURE_COUNT)
        if failures & (failures - 1) == 0:
            # An unavailable sink can affect every request. Log cumulative powers of two, without tags or payloads.
            with contextlib.suppress(Exception):
                enhanced_logger.get_logger().warning(
                    "Optional telemetry operation failed",
                    event="telemetry.operation_failed",
                    data={"operation": operation, "failure_count": failures, "error_type": type(exc).__name__},
                )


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
    with suppress_telemetry_errors(operation="metric.increment"):
        if include_tenant:
            MetricsClient.get().increment(metric, tags=tags)
        else:
            MetricsClient.get().increment(metric, tags=tags, include_tenant=False)


def safe_histogram(metric: str, value: float, tags: list[str] | None = None, *, include_tenant: bool = True) -> None:
    """Fire-and-forget histogram emission for hot-path latency timings."""
    with suppress_telemetry_errors(operation="metric.histogram"):
        if include_tenant:
            MetricsClient.get().histogram(metric, value, tags=tags)
        else:
            MetricsClient.get().histogram(metric, value, tags=tags, include_tenant=False)


def safe_gauge(metric: str, value: float, tags: list[str] | None = None, *, include_tenant: bool = True) -> None:
    """Fire-and-forget gauge emission for bounded process-level state."""
    with suppress_telemetry_errors(operation="metric.gauge"):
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
