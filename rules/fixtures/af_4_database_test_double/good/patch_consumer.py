# path: tests/unit/test_example.py
from unittest.mock import patch


def test_reads(monkeypatch, session):
    monkeypatch.setattr("agentflow_core.agents.conversation_memory.get_async_session", session)
    with patch("agentflow_core.settings.tenant_config_service.resolved_tenant_name", return_value="t1"):
        pass
