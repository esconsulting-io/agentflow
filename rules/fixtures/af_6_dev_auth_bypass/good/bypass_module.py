# path: tests/fixtures/dev_auth_bypass.py
import pytest


@pytest.fixture
def dev_auth_bypass(monkeypatch):
    from agentflow_core.config.settings import settings

    monkeypatch.setattr(settings, "DEV_AUTH_BYPASS", True)
