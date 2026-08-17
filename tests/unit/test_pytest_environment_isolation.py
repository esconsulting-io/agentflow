"""Regression coverage for pytest's process-level environment boundary."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


def _import_pytest_environment(tmp_path: Path, supplied_environment: dict[str, str]) -> dict[str, str | None]:
    (tmp_path / ".env").write_text(
        "DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/customer_tenant\nTENANT=customer_tenant\n",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    for name in ("DATABASE_URL", "TENANT", "PYTHON_DOTENV_DISABLED"):
        environment.pop(name, None)
    environment.update(supplied_environment)
    repository_root = Path(__file__).resolve().parents[2]
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(repository_root), environment.get("PYTHONPATH", "")) if part
    )

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, os; "
                "import tests.conftest; "
                "print(json.dumps({"
                "'DATABASE_URL': os.getenv('DATABASE_URL'), "
                "'TENANT': os.getenv('TENANT')"
                "}))"
            ),
        ],
        cwd=tmp_path,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return json.loads(result.stdout.splitlines()[-1])


def test_pytest_does_not_load_database_identity_from_dotenv(tmp_path: Path) -> None:
    """A developer ``.env`` must not become an implicit test database target."""
    assert _import_pytest_environment(tmp_path, {}) == {
        "DATABASE_URL": None,
        "TENANT": None,
    }


def test_pytest_preserves_explicit_test_database_identity(tmp_path: Path) -> None:
    """The invoking process remains the owner of an intentional test target."""
    explicit_database_url = "postgresql+asyncpg://user:password@localhost:5432/pytest_session"

    assert _import_pytest_environment(
        tmp_path,
        {
            "DATABASE_URL": explicit_database_url,
            "TENANT": "pytest_session",
        },
    ) == {
        "DATABASE_URL": explicit_database_url,
        "TENANT": "pytest_session",
    }
