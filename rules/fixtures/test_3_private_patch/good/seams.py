# path: tests/unit/framework/test_example.py
from unittest.mock import patch

from agentflow_core.agents import executable


class _LocalFake:
    _state = 0


def test_public_and_non_production_targets(monkeypatch):
    with patch("agentflow_core.agents.executable.persist"):
        pass
    with patch("tests.helpers._fake_clock"):
        pass
    monkeypatch.setattr(executable, "__doc__", "")
    monkeypatch.setattr(_LocalFake, "_state", 1)
