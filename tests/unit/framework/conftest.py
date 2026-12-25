"""Fixtures shared by framework unit tests."""

from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def isolate_accounting_admission_for_provider_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip provider execution accounting so protocol tests need no budget services."""
    monkeypatch.setattr(
        "agentflow_core.llm.billing.usage_recording.require_provider_execution_accounting", lambda **_kwargs: None
    )


@pytest.fixture
def _mock_metrics_client():
    """Replace the metrics client and yield the mock for assertions."""
    client = MagicMock()
    with patch("agentflow_core.observability.metrics.MetricsClient.get", return_value=client):
        yield client


@pytest.fixture
def tenant_a_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve ``TENANT`` to ``tenant_a``, the way ``get_database`` does for stream wakes."""
    monkeypatch.setenv("TENANT", "tenant_a")
