"""Exercise the shipped sandbox client against HTTP and host-RPC boundaries."""

from pathlib import Path
import subprocess

import pytest

from framework.tools.sandbox.deno_argv import deno_executable_ready, resolve_deno_path


@pytest.mark.unit
@pytest.mark.skipif(not deno_executable_ready(), reason="Deno executable required")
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
