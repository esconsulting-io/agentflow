from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from framework.database.postgresql import PostgreSQLDatabase
from tests.utils.postgresql_helpers import make_postgresql_db

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Result:
    def __init__(self, row: SimpleNamespace | None) -> None:
        self.row = row

    def scalar_one_or_none(self) -> SimpleNamespace | None:
        return self.row


class _Session:
    def __init__(self, row: SimpleNamespace | None) -> None:
        self.row = row
        self.statements: list[object] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    def begin(self) -> _Session:
        return self

    async def execute(self, statement: object) -> _Result:
        self.statements.append(statement)
        return _Result(self.row)


def _run(*, evaluation_status: str) -> SimpleNamespace:
    now = datetime(2026, 7, 22, 12, 0)
    return SimpleNamespace(
        id="run-1",
        conversation_id="conv-1",
        message_id="message-1",
        root_call_id="call-1",
        user_id="user-1",
        status="completed",
        started_at=now,
        updated_at=now,
        completed_at=now,
        error_info=None,
        extra_metadata={
            "unrelated": {"preserve": True},
            "guardrails": {
                "review": {"status": "completed"},
                "evaluation": {"status": evaluation_status, "evaluated_at": "earlier"},
            },
        },
    )


def _db(session: _Session) -> PostgreSQLDatabase:
    db = make_postgresql_db()
    db.install_session_factory(lambda: session)  # type: ignore[arg-type]
    return db


@pytest.mark.asyncio
async def test_guardrail_evaluation_cas_initializes_settlement_without_losing_keyed_audits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TENANT", "tenant_a")
    row = _run(evaluation_status="unused")
    guardrails = row.extra_metadata["guardrails"]
    guardrails.pop("evaluation")
    guardrails["evaluations"] = {"response:blocking": {"status": "allowed"}}

    updated = await _db(_Session(row)).update_conversation_run_guardrail_evaluation_if_status(
        "run-1",
        expected_status=None,
        evaluation_updates={"status": "block_pending"},
    )

    assert updated is not None
    assert updated.metadata["guardrails"] == {
        "review": {"status": "completed"},
        "evaluations": {"response:blocking": {"status": "allowed"}},
        "evaluation": {"status": "block_pending"},
    }


@pytest.mark.asyncio
async def test_guardrail_evaluation_cas_locks_row_and_preserves_sibling_metadata() -> None:
    row = _run(evaluation_status="block_pending")
    session = _Session(row)

    with patch("framework.database.postgresql.notify_conversation_stream_changed", new=AsyncMock()) as notify:
        updated = await _db(session).update_conversation_run_guardrail_evaluation_if_status(
            "run-1",
            expected_status="block_pending",
            evaluation_updates={"status": "blocked_not_applied", "error_type": "interrupted"},
        )

    assert updated is not None
    assert updated.metadata == {
        "unrelated": {"preserve": True},
        "guardrails": {
            "review": {"status": "completed"},
            "evaluation": {
                "status": "blocked_not_applied",
                "evaluated_at": "earlier",
                "error_type": "interrupted",
            },
        },
    }
    statement = str(session.statements[0].compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in statement
    notify.assert_awaited_once_with("conv-1")


@pytest.mark.asyncio
async def test_guardrail_evaluation_cas_does_not_overwrite_concurrent_terminal_status() -> None:
    row = _run(evaluation_status="blocked")
    original_metadata = row.extra_metadata

    with patch("framework.database.postgresql.notify_conversation_stream_changed", new=AsyncMock()) as notify:
        updated = await _db(_Session(row)).update_conversation_run_guardrail_evaluation_if_status(
            "run-1",
            expected_status="block_pending",
            evaluation_updates={"status": "blocked_not_applied"},
        )

    assert updated is None
    assert row.extra_metadata is original_metadata
    assert row.extra_metadata["guardrails"]["evaluation"]["status"] == "blocked"
    notify.assert_not_awaited()
