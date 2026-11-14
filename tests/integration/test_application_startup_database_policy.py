"""Application startup with no database configuration.

Starting without DATABASE_URL or Aurora settings requires the explicit
``AGENTFLOW_ALLOW_NO_DATABASE=true``; a non-production ``ENVIRONMENT`` alone
does not allow it. Each case runs real startup in a fresh interpreter so the
setting is parsed from the process environment exactly as the server does.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

pytestmark = [pytest.mark.integration]

_DATABASE_ENV = (
    "DATABASE_URL",
    "AURORA_ENDPOINT",
    "AURORA_USERNAME",
    "AURORA_PASSWORD",
    "AGENTFLOW_ALLOW_NO_DATABASE",
    "PREWARM_TENANTS",
    "TENANT",
)

_STARTUP_SCRIPT = textwrap.dedent(
    """
    import asyncio

    from framework.bootstrap.startup import Application


    async def main() -> None:
        application = Application()
        await application.startup()
        assert application.is_initialized()
        await application.shutdown()


    asyncio.run(main())
    """
)


def _run_startup(**environment_overrides: str) -> subprocess.CompletedProcess[str]:
    environment = {name: value for name, value in os.environ.items() if name not in _DATABASE_ENV}
    environment.update(PYTHON_DOTENV_DISABLED="1", ENVIRONMENT="development", **environment_overrides)
    return subprocess.run(
        [sys.executable, "-c", _STARTUP_SCRIPT],
        capture_output=True,
        check=False,
        env=environment,
        text=True,
        timeout=180,
    )


def test_startup_without_database_configuration_requires_the_explicit_flag() -> None:
    refused = _run_startup()

    assert refused.returncode == 1
    assert "RuntimeError: Database configuration is required for AgentFlow startup" in refused.stderr


def test_startup_without_database_configuration_starts_with_the_explicit_flag() -> None:
    started = _run_startup(AGENTFLOW_ALLOW_NO_DATABASE="true")

    assert started.returncode == 0, started.stderr
