"""Exercise the shipped sandbox client against HTTP and host-RPC boundaries."""

from pathlib import Path
import subprocess

import pytest

from framework.tools.sandbox.deno_argv import resolve_deno_path
from tests.fixtures.prerequisites import deno_executable  # noqa: F401 - pytest fixture


@pytest.mark.usefixtures("deno_executable")
def test_integration_client_contract():
    root = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [resolve_deno_path(), "test", "--no-prompt", str(root / "sandbox/agentflow-sandbox/tests/integration_test.ts")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
