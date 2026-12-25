"""The one place a test may turn on the local development auth bypass.

``DEV_AUTH_BYPASS`` is off in the test process (the root conftest removes it from the environment). With it on, a
request without a bearer token is the local developer and the developer is a tenant admin, so a suite that ran with
it on would pass routes that forget their permission check. A test of how something treats the bypass requests the
``dev_auth_bypass`` fixture; every other test acts as an explicit principal (``tests/fixtures/api_client.py``).
AF-6/dev-auth-bypass rejects switching the flag anywhere else in ``tests/``.
"""

from __future__ import annotations

import pytest


@pytest.fixture
def dev_auth_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn ``DEV_AUTH_BYPASS`` on for this test."""
    from agentflow_core.config.settings import settings

    monkeypatch.setattr(settings, "DEV_AUTH_BYPASS", True)
