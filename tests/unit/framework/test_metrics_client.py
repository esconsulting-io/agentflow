from unittest.mock import MagicMock

import pytest

from agentflow_core.context.tool_context import clear_context, set_tenant_context
from agentflow_core.observability.metrics import MetricsClient, safe_histogram


@pytest.fixture(autouse=True)
def _clear_tool_context():
    clear_context()
    yield
    clear_context()


def _enabled_client() -> tuple[MetricsClient, MagicMock]:
    client = MetricsClient()
    statsd = MagicMock()
    client._sink = lambda: statsd  # type: ignore[method-assign]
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

    client.gauge("depth", 3, tags=["tenant:tenant-b", "queue:batch_jobs"])

    statsd.gauge.assert_called_once_with(
        "depth",
        3,
        tags=["tenant:tenant-b", "queue:batch_jobs"],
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


@pytest.mark.parametrize("operation", ["metric.histogram", "llmobs.mark_span_error"])
def test_optional_telemetry_failures_continue_with_sampled_payload_free_diagnostics(monkeypatch, operation):
    from itertools import count

    from agentflow_core.observability import llmobs, metrics

    class _BrokenMetricsClient:
        def histogram(self, *_args, **_kwargs):
            raise RuntimeError("authorization=Bearer private-metric-token")

    class _BrokenSpan:
        def set_tags(self, _tags):
            raise RuntimeError("authorization=Bearer private-span-token")

    monkeypatch.setattr("agentflow_core.observability.metrics.MetricsClient.get", lambda: _BrokenMetricsClient())
    monkeypatch.setattr(metrics, "TELEMETRY_FAILURE_COUNT", count(1))
    logger = MagicMock()
    monkeypatch.setattr("agentflow_core.observability.enhanced_logger.get_logger", lambda: logger)

    for _ in range(5):
        if operation == "metric.histogram":
            safe_histogram("latency", 1.2, tags=["route:/ready"])
        else:
            llmobs.mark_llmobs_span_error(span=_BrokenSpan(), error_type="ToolError")

    assert [call.kwargs for call in logger.warning.call_args_list] == [
        {
            "event": "telemetry.operation_failed",
            "data": {"operation": operation, "failure_count": failures, "error_type": "RuntimeError"},
        }
        for failures in (1, 2, 4)
    ]
    assert "private-" not in str(logger.warning.call_args_list)
