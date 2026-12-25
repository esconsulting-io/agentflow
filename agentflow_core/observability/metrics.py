"""Metrics through the vendor-neutral backend, with bounded tag values (OBS-3, C29).

``safe_increment`` / ``safe_histogram`` / ``safe_gauge`` are the call-site API; ``MetricsClient`` is the same surface
for hot loops. Tags are ``key:value`` strings. Each metric keeps at most ``MAX_TAG_VALUES_PER_KEY`` distinct values per
tag key; later new values are sent as ``key:_other`` and logged once (``telemetry.metric_tag_overflow``), so an id
that slips into a tag cannot explode the backend's cardinality.
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from functools import cache
from itertools import count
import threading

from agentflow_core.observability import enhanced_logger
from agentflow_core.observability.backend import MetricsSink, observability_backend
from agentflow_core.tenant_scope import current_tenant_id

MAX_TAG_VALUES_PER_KEY = 500
# Distinct (metric, tag key) pairs tracked; past this, tags on new pairs collapse to ``_other`` as well.
MAX_TRACKED_TAG_KEYS = 10_000
OVERFLOW_TAG_VALUE = "_other"


class _TagBounds:
    """Caps the distinct values each (metric, tag key) pair may send. Process-local; memory is bounded by the caps."""

    def __init__(self, *, max_values: int, max_keys: int) -> None:
        self._max_values = max_values
        self._max_keys = max_keys
        self._seen: dict[tuple[str, str], set[str]] = {}
        self._lock = threading.Lock()

    def bound(self, metric: str, tags: list[str] | None) -> list[str] | None:
        if not tags:
            return tags
        bounded: list[str] = []
        overflowed: list[str] = []
        with self._lock:
            for tag in tags:
                key, separator, value = tag.partition(":")
                if not separator:
                    key, value = "", tag
                values = self._seen.get((metric, key))
                if values is None and len(self._seen) < self._max_keys:
                    values = self._seen[(metric, key)] = set()
                if values is not None and (value in values or len(values) < self._max_values):
                    values.add(value)
                    bounded.append(tag)
                    continue
                bounded.append(f"{key}:{OVERFLOW_TAG_VALUE}" if key else OVERFLOW_TAG_VALUE)
                marker = (metric, f"{key}\0overflow")
                if marker not in self._seen and len(self._seen) < self._max_keys:
                    self._seen[marker] = set()
                    overflowed.append(key)
        for key in overflowed:
            enhanced_logger.get_logger().warning(
                "Metric tag has too many distinct values; new values are sent as _other",
                event="telemetry.metric_tag_overflow",
                data={"metric": metric, "tag_key": key, "max_values": self._max_values},
            )
        return bounded


_TAG_BOUNDS = _TagBounds(max_values=MAX_TAG_VALUES_PER_KEY, max_keys=MAX_TRACKED_TAG_KEYS)


class MetricsClient:
    """Counters, histograms and gauges sent to the active backend's metrics sink.

    Every method is a no-op when the backend has no metrics signal (no backend, ``AGENTFLOW_METRICS_ENABLED=false``,
    or Datadog without ``DD_TRACE_ENABLED=true``). Each call adds a ``tenant:<id>`` tag from the tool context unless
    the caller passes one or ``include_tenant=False``.
    """

    @classmethod
    def get(cls) -> MetricsClient:
        return _cached_metrics_client()

    @staticmethod
    def _sink() -> MetricsSink | None:
        return observability_backend().metrics

    def increment(
        self, metric: str, value: int = 1, tags: list[str] | None = None, *, include_tenant: bool = True
    ) -> None:
        sink = self._sink()
        if sink is not None:
            sink.increment(metric, value, tags=self._tags(metric, tags, include_tenant=include_tenant))

    def histogram(
        self, metric: str, value: float, tags: list[str] | None = None, *, include_tenant: bool = True
    ) -> None:
        sink = self._sink()
        if sink is not None:
            sink.histogram(metric, value, tags=self._tags(metric, tags, include_tenant=include_tenant))

    def gauge(self, metric: str, value: float, tags: list[str] | None = None, *, include_tenant: bool = True) -> None:
        sink = self._sink()
        if sink is not None:
            sink.gauge(metric, value, tags=self._tags(metric, tags, include_tenant=include_tenant))

    def _tags(self, metric: str, tags: list[str] | None, *, include_tenant: bool) -> list[str] | None:
        return _TAG_BOUNDS.bound(metric, self._with_tenant_tag(tags) if include_tenant else tags)

    def _with_tenant_tag(self, tags: list[str] | None) -> list[str] | None:
        tenant_id = current_tenant_id.get()
        if not tenant_id:
            return tags
        tenant_tag = f"tenant:{tenant_id}"
        if tags is None:
            return [tenant_tag]
        if any(tag.startswith("tenant:") for tag in tags):
            return tags
        return [*tags, tenant_tag]


TELEMETRY_FAILURE_COUNT = count(1)


@contextlib.contextmanager
def suppress_telemetry_errors(*, operation: str) -> Iterator[None]:
    """Count and sample failed optional instrumentation without recording payloads."""
    try:
        yield
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: telemetry diagnostics stay payload-free
    except Exception as exc:  # noqa: BLE001 — optional telemetry cannot interrupt the operation being measured.
        failures = next(TELEMETRY_FAILURE_COUNT)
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

    Wraps the full ``MetricsClient`` lifecycle (backend lookup, sink call) in
    one try/except so hot-path callers can emit metrics without guarding
    against an unavailable metrics sink themselves.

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
