from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from framework.budget.activation import MAX_ACTIVATION_BATCH_SIZE, BudgetBackfillProgress
from scripts import backfill_legacy_budget_usage as command


class _FakeEngine:
    def __init__(self) -> None:
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True


class _FakeResult:
    def __init__(self, value: int) -> None:
        self._value = value

    def scalar_one(self) -> int:
        return self._value


class _FakeSession:
    def __init__(self, remaining: int) -> None:
        self._remaining = remaining
        self.statements: list[str] = []

    async def execute(self, statement: object) -> _FakeResult:
        self.statements.append(" ".join(str(statement).split()))
        return _FakeResult(self._remaining)

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> _FakeEngine:
    fake = _FakeEngine()
    monkeypatch.setattr(command, "create_async_engine", lambda _url: fake)
    return fake


def test_missing_database_url_is_rejected_without_guessing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert command.main([]) == 2

    assert json.loads(capsys.readouterr().err) == {
        "error": "--database-url or DATABASE_URL is required",
        "status": "rejected",
    }


def test_database_url_falls_back_to_the_environment(
    monkeypatch: pytest.MonkeyPatch,
    engine: _FakeEngine,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://operator@database/tenant")
    session = _FakeSession(remaining=0)
    monkeypatch.setattr(command, "async_sessionmaker", lambda *_args, **_kwargs: lambda: session)

    assert command.main(["--dry-run"]) == 0

    assert json.loads(capsys.readouterr().out)["status"] == "dry_run"


def test_dry_run_reports_remaining_rows_and_attributes_none(
    monkeypatch: pytest.MonkeyPatch,
    engine: _FakeEngine,
    capsys: pytest.CaptureFixture[str],
) -> None:
    session = _FakeSession(remaining=4291)
    monkeypatch.setattr(command, "async_sessionmaker", lambda *_args, **_kwargs: lambda: session)
    driver = AsyncMock()
    monkeypatch.setattr(command, "drive_legacy_budget_backfill", driver)

    assert command.main(["--database-url", "postgresql+asyncpg://operator@database/tenant", "--dry-run"]) == 0

    assert json.loads(capsys.readouterr().out) == {"rows_remaining": 4291, "status": "dry_run"}
    driver.assert_not_awaited()
    assert session.statements == [
        "SELECT COUNT(*) AS historical_usage_events_requiring_backfill "
        "FROM llm_usage_events WHERE budget_subject_key IS NULL"
    ]
    assert engine.disposed is True


def test_backfill_drives_the_existing_driver_and_reports_its_progress(
    monkeypatch: pytest.MonkeyPatch,
    engine: _FakeEngine,
    capsys: pytest.CaptureFixture[str],
) -> None:
    session_factory = object()
    monkeypatch.setattr(command, "async_sessionmaker", lambda *_args, **_kwargs: session_factory)
    driver = AsyncMock(
        return_value=BudgetBackfillProgress(
            state="backfilling",
            rows_backfilled=1200,
            elapsed_seconds=3.5,
            outcome="exhausted",
        )
    )
    monkeypatch.setattr(command, "drive_legacy_budget_backfill", driver)

    exit_code = command.main(["--database-url", "postgresql+asyncpg://operator@database/tenant", "--batch-size", "250"])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == {
        "elapsed_seconds": 3.5,
        "rows_backfilled": 1200,
        "state": "backfilling",
        "status": "exhausted",
    }
    driver.assert_awaited_once_with(session_factory, batch_size=250)
    assert engine.disposed is True


def test_batch_size_defaults_to_the_driver_maximum(
    monkeypatch: pytest.MonkeyPatch,
    engine: _FakeEngine,
) -> None:
    monkeypatch.setattr(command, "async_sessionmaker", lambda *_args, **_kwargs: object())
    driver = AsyncMock(
        return_value=BudgetBackfillProgress(
            state="active",
            rows_backfilled=0,
            elapsed_seconds=0.1,
            outcome="exhausted",
        )
    )
    monkeypatch.setattr(command, "drive_legacy_budget_backfill", driver)

    assert command.main(["--database-url", "postgresql+asyncpg://operator@database/tenant"]) == 0

    assert driver.await_args.kwargs == {"batch_size": MAX_ACTIVATION_BATCH_SIZE}
