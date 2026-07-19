from unittest.mock import MagicMock

import pytest

from app import lifespan as lifespan_module


def test_worker_mode_defaults_to_both(monkeypatch):
    """Default is ``both`` so existing single-replica deployments don't
    silently lose batch processing / outbox draining / scheduled jobs on
    upgrade. Multi-replica deployments must explicitly set
    ``WORKER_MODE=web`` on extra API replicas."""
    monkeypatch.delenv("WORKER_MODE", raising=False)

    assert lifespan_module.resolve_worker_mode() == "both"


def test_worker_mode_accepts_known_modes(monkeypatch):
    for mode in ("web", "worker", "both"):
        monkeypatch.setenv("WORKER_MODE", mode)
        assert lifespan_module.resolve_worker_mode() == mode


def test_worker_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("WORKER_MODE", "sidecar")

    with pytest.raises(RuntimeError, match="WORKER_MODE"):
        lifespan_module.resolve_worker_mode()


def test_llmobs_disabled_is_noop(monkeypatch):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "false")
    enable = MagicMock()
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", enable)

    lifespan_module._enable_llmobs()

    enable.assert_not_called()


def test_llmobs_enable_succeeds(monkeypatch):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "true")
    monkeypatch.setenv("DD_LLMOBS_ML_APP", "test-agentflow")
    enable = MagicMock()
    info = MagicMock()
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", enable)
    monkeypatch.setattr(lifespan_module.logger, "info", info)

    lifespan_module._enable_llmobs()

    enable.assert_called_once_with(ml_app="test-agentflow")
    info.assert_called_once_with("Datadog LLM Observability enabled (ml_app=test-agentflow)")


@pytest.mark.parametrize(
    "error",
    [
        ImportError("ddtrace unavailable"),
        OSError("Datadog transport unavailable"),
        RuntimeError("Datadog initialization failed"),
        ValueError("DD_API_KEY is required for agentless mode"),
    ],
)
def test_llmobs_known_setup_failures_warn_without_escaping(monkeypatch, error):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "true")
    enable = MagicMock(side_effect=error)
    warning = MagicMock()
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", enable)
    monkeypatch.setattr(lifespan_module.logger, "warning", warning)

    lifespan_module._enable_llmobs()

    warning.assert_called_once_with(
        "Failed to enable Datadog LLM Observability",
        event="llmobs.enable_failed",
        data={"error_type": type(error).__name__},
        exc_info=True,
    )


def test_llmobs_unexpected_errors_surface(monkeypatch):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "true")
    enable = MagicMock(side_effect=TypeError("unexpected API misuse"))
    warning = MagicMock()
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", enable)
    monkeypatch.setattr(lifespan_module.logger, "warning", warning)

    with pytest.raises(TypeError, match="unexpected API misuse"):
        lifespan_module._enable_llmobs()

    warning.assert_not_called()
