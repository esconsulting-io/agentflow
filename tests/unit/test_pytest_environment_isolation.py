"""Regression coverage for pytest's process-level environment boundary."""

from __future__ import annotations

import gc
import os
from pathlib import Path

from dotenv import load_dotenv
import pytest


def test_pytest_does_not_load_database_identity_from_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer ``.env`` must not become an implicit test database target.

    Application modules call ``load_dotenv()`` at import time; inside the pytest
    process those calls must leave the database identity to the invoking shell.
    """
    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text(
        "DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/customer_tenant\nTENANT=customer_tenant\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("TENANT", raising=False)
    monkeypatch.chdir(tmp_path)

    assert load_dotenv(dotenv_path) is False
    assert load_dotenv() is False

    assert "DATABASE_URL" not in os.environ
    assert "TENANT" not in os.environ


def test_garbage_collection_runs_during_tests() -> None:
    """``tests/conftest.py`` stops the collector for collection; left off, a worker's memory would only grow."""
    assert gc.isenabled()
    assert gc.get_threshold()[0] > 0
