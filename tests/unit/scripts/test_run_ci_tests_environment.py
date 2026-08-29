from __future__ import annotations

import os
from pathlib import Path
import subprocess

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = PROJECT_ROOT / "scripts" / "run_ci_tests.sh"


def test_blocking_ci_shard_fails_before_pytest_when_services_are_unconfigured(tmp_path: Path) -> None:
    env = {
        "PATH": os.environ["PATH"],
        "CI_TEST_SHARD": "serial",
        "CI_REPORT_DIR": str(tmp_path / "reports"),
    }

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert "requires PostgreSQL tenant and Redis services" in result.stderr
    assert "DATABASE_URL TENANT REDIS_URL" in result.stderr
    assert not (tmp_path / "reports").exists()
