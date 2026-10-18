from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_gitignore_excludes_local_credentials_directory() -> None:
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()

    assert "credentials/" in gitignore


def test_dockerignore_excludes_local_credentials_directory() -> None:
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    assert "credentials/" in dockerignore


def test_google_service_account_key_is_not_tracked() -> None:
    result = subprocess.run(
        ["git", "ls-files", "--", "credentials/service_account.json"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
        text=True,
    )

    assert result.stdout == ""
