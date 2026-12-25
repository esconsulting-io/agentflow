# path: tests/unit/framework/test_example.py
from unittest.mock import patch

from agentflow_core.agents import executable


def test_private_string_target(monkeypatch):
    with patch("agentflow_core.agents.executable._persist"):  # expect: TEST-3/private-patch
        pass
    monkeypatch.setattr("agentflow_core.agents.executable._persist", None)  # expect: TEST-3/private-patch


def test_private_object_target(monkeypatch):
    with patch.object(executable, "_persist"):  # expect: TEST-3/private-patch
        pass
    monkeypatch.setattr(executable, "_persist", None)  # expect: TEST-3/private-patch
