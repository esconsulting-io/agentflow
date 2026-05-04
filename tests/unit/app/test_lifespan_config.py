import pytest

from app.lifespan import resolve_worker_mode


def test_worker_mode_defaults_to_both(monkeypatch):
    """Default is ``both`` so existing single-replica deployments don't
    silently lose batch processing / outbox draining / scheduled jobs on
    upgrade. Multi-replica deployments must explicitly set
    ``WORKER_MODE=web`` on extra API replicas."""
    monkeypatch.delenv("WORKER_MODE", raising=False)

    assert resolve_worker_mode() == "both"


def test_worker_mode_accepts_known_modes(monkeypatch):
    for mode in ("web", "worker", "both"):
        monkeypatch.setenv("WORKER_MODE", mode)
        assert resolve_worker_mode() == mode


def test_worker_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("WORKER_MODE", "sidecar")

    with pytest.raises(RuntimeError, match="WORKER_MODE"):
        resolve_worker_mode()
