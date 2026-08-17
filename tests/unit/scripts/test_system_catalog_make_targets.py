from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    "target",
    [
        "sync-code",
        "sync-code-docker",
    ],
)
def test_system_catalog_make_targets_run_canonical_sync(target: str) -> None:
    result = subprocess.run(
        ["make", "--dry-run", target],
        cwd=PROJECT_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )

    assert sum(line.endswith("python scripts/sync_system_catalog.py") for line in result.stdout.splitlines()) == 1
    assert "seed_system_tools.py" not in result.stdout
