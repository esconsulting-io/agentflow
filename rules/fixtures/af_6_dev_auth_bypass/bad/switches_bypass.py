# path: tests/unit/test_example.py
import os
from unittest.mock import patch

from agentflow_core.config.settings import settings


def test_admin_route(monkeypatch):
    monkeypatch.setattr(settings, "DEV_AUTH_BYPASS", True)  # expect: AF-6/dev-auth-bypass
    monkeypatch.setattr("agentflow_core.config.settings.settings.DEV_AUTH_BYPASS", True)  # expect: AF-6/dev-auth-bypass
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")  # expect: AF-6/dev-auth-bypass
    os.environ.setdefault("DEV_AUTH_BYPASS", "true")  # expect: AF-6/dev-auth-bypass
    os.environ["DEV_AUTH_BYPASS"] = "true"  # expect: AF-6/dev-auth-bypass
    settings.DEV_AUTH_BYPASS = False  # expect: AF-6/dev-auth-bypass
    with patch.object(settings, "DEV_AUTH_BYPASS", True):  # expect: AF-6/dev-auth-bypass
        pass


def test_subprocess_env():
    environment = dict(os.environ)
    environment.update(DEV_AUTH_BYPASS="false")  # expect: AF-6/dev-auth-bypass
    return {"DEV_AUTH_BYPASS": "true", **environment}  # expect: AF-6/dev-auth-bypass
