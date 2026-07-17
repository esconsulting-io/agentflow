from unittest.mock import MagicMock

import pytest

from framework.context.tool_context import clear_context, set_tenant_context
from framework.observability.metrics import MetricsClient, safe_histogram

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_tool_context():
    clear_context()
    yield
    clear_context()


def _enabled_client() -> tuple[MetricsClient, MagicMock]:
    client = MetricsClient.__new__(MetricsClient)
    statsd = MagicMock()
    client._enabled = True
    client._statsd = statsd
    return client, statsd


def test_metrics_client_appends_tenant_tag_when_context_is_set():
    client, statsd = _enabled_client()
    set_tenant_context("tenant-a")

    client.increment("requests", tags=["route:/ready"])
    client.histogram("latency", 1.2, tags=None)
    client.gauge("depth", 3, tags=["queue:outbox"])

    statsd.increment.assert_called_once_with("requests", 1, tags=["route:/ready", "tenant:tenant-a"])
    statsd.histogram.assert_called_once_with("latency", 1.2, tags=["tenant:tenant-a"])
    statsd.gauge.assert_called_once_with("depth", 3, tags=["queue:outbox", "tenant:tenant-a"])


def test_metrics_client_does_not_append_tenant_tag_when_caller_provides_one():
    client, statsd = _enabled_client()
    set_tenant_context("tenant-a")

    client.gauge("depth", 3, tags=["tenant:tenant-b", "queue:scheduled_wakeups"])

    statsd.gauge.assert_called_once_with(
        "depth",
        3,
        tags=["tenant:tenant-b", "queue:scheduled_wakeups"],
    )


def test_metrics_client_omits_tenant_tag_when_context_is_absent():
    client, statsd = _enabled_client()

    client.increment("requests", tags=["route:/ready"])

    statsd.increment.assert_called_once_with("requests", 1, tags=["route:/ready"])


def test_metrics_client_can_disable_high_cardinality_tenant_tag():
    client, statsd = _enabled_client()
    set_tenant_context("tenant-a")

    client.gauge("database.admission.active", 2, tags=["scope:process"], include_tenant=False)

    statsd.gauge.assert_called_once_with("database.admission.active", 2, tags=["scope:process"])


def test_safe_histogram_swallows_metrics_client_errors(monkeypatch):
    class _BrokenMetricsClient:
        def histogram(self, *_args, **_kwargs):
            raise RuntimeError("statsd unavailable")

    monkeypatch.setattr("framework.observability.metrics.MetricsClient.get", lambda: _BrokenMetricsClient())

    safe_histogram("latency", 1.2, tags=["route:/ready"])
