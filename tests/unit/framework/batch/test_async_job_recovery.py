"""Characterization of the stale async job recovery phases that need no database."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.batch import async_job_recovery
from agentflow_core.batch.async_job_recovery import (
    _owned_execution_part_ids,
    _parse_stale_job_metadata,
    _quarantine_invalid_metadata_jobs,
    _recovery_candidate,
    recover_stale_async_jobs,
)
from agentflow_core.config.settings import ASYNC_STALE_RECOVERY_MAX_ATTEMPTS
from agentflow_core.database.job_control.job_recovery import STALE_ASYNC_RECOVERY_EXHAUSTED_ERROR

NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)


class _RecordingSession:
    """Records each statement's SQL text and commit/rollback in call order.

    The stale-job claim (``SELECT ... FROM batch_jobs ... FOR UPDATE SKIP LOCKED``) returns ``stale_rows``;
    every other statement returns no rows.
    """

    def __init__(self, stale_rows: list[Any] | None = None) -> None:
        self.calls: list[str] = []
        self.stale_rows = stale_rows or []

    async def execute(self, statement: Any, params: Any = None) -> Any:
        sql = str(statement)
        self.calls.append(sql)
        rows = self.stale_rows if "FROM batch_jobs" in sql and "SKIP LOCKED" in sql else []
        return SimpleNamespace(fetchall=lambda: rows)

    async def commit(self) -> None:
        self.calls.append("commit")

    async def rollback(self) -> None:
        self.calls.append("rollback")

    def begin(self) -> _Transaction:
        return _Transaction(self)


class _Transaction:
    """``AsyncSession.begin()``: commits when the block exits cleanly, rolls back when it raises."""

    def __init__(self, session: _RecordingSession) -> None:
        self.session = session

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: object, *_exc: object) -> None:
        await (self.session.rollback() if exc_type is not None else self.session.commit())


class _SessionContext:
    def __init__(self, session: _RecordingSession) -> None:
        self.session = session

    async def __aenter__(self) -> _RecordingSession:
        return self.session

    async def __aexit__(self, *_exc: object) -> None:
        return None


def _row(job_id: str, metadata: Any, *, invalid: bool = False, failed_attempts: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        id=job_id,
        total_items=2,
        metadata=metadata,
        started_at=NOW,
        failed_attempts=failed_attempts,
        observed_at=NOW,
        invalid_metadata=invalid,
    )


def test_parse_keeps_recoverable_jobs_and_marks_response_owners() -> None:
    rows = [
        _row("tool", {"operation": "tool_async", "config": {"tool_call_id": " call "}}),
        _row("text", json.dumps({"operation": "sub_agent_async", "config": {}})),
        _row("bad-json", "{not json"),
        _row("not-dict", ["x"]),
        _row("other-op", {"operation": "sentiment"}),
        _row("legacy-label", {"operation": "tool_async", "tenant_id": "t2", "config": {}}),
        _row("blank-call", {"operation": "tool_async", "config": {"tool_call_id": "  "}}),
    ]

    parsed, response_ids = _parse_stale_job_metadata(rows)

    assert list(parsed) == ["tool", "text", "legacy-label", "blank-call"]
    assert parsed["text"][1] == {}
    assert response_ids == ["tool"]


def test_candidate_without_items_requeues_until_attempts_are_exhausted() -> None:
    fresh = _recovery_candidate(_row("j", {}), metadata={}, config={}, summary=None, response_item_rows=[])
    assert (fresh.status, fresh.error, fresh.abandonment_reason, fresh.item_count) == (None, None, "lease_expired", 0)

    exhausted = _recovery_candidate(
        _row("j", {}, failed_attempts=ASYNC_STALE_RECOVERY_MAX_ATTEMPTS - 1),
        metadata={},
        config={},
        summary=None,
        response_item_rows=[],
    )
    assert (exhausted.status, exhausted.error, exhausted.abandonment_reason) == (
        "failed",
        STALE_ASYNC_RECOVERY_EXHAUSTED_ERROR,
        "stale_recovery_exhausted",
    )


def test_candidate_with_completed_items_is_terminal_and_keeps_its_last_item_instant() -> None:
    summary = SimpleNamespace(
        item_count=2, all_completed=True, any_failed=False, any_cancelled=False, last_item_processed_at=NOW
    )
    candidate = _recovery_candidate(_row("j", {}), metadata={}, config={}, summary=summary, response_item_rows=["r"])
    assert (candidate.status, candidate.item_count, candidate.last_item_processed_at) == ("completed", 2, NOW)
    assert candidate.response_item_rows == ["r"]


def test_owned_execution_part_ids_cover_only_background_jobs_with_a_call_in_the_given_set() -> None:
    def candidate(job_id: str, operation: str, config: dict[str, Any]) -> Any:
        return _recovery_candidate(
            _row(job_id, {}), metadata={"operation": operation}, config=config, summary=None, response_item_rows=[]
        )

    call = {"tool_call_id": "call-1", "conversation_id": "conv-1"}
    candidates = [
        candidate("a", "tool_async", call),
        candidate("b", "sub_agent_async", {"tool_call_id": "call-2", "conversation_id": "conv-1"}),
        candidate("c", "question_answer_follow_up", call),
        candidate("d", "tool_async", {"tool_call_id": "call-3"}),
    ]

    part_ids = _owned_execution_part_ids(candidates, {"a", "c", "d"})

    assert part_ids == [candidates[0].execution_call()[1]]


async def test_quarantine_is_a_no_op_without_invalid_rows() -> None:
    session = _RecordingSession()
    assert await _quarantine_invalid_metadata_jobs(session, [_row("ok", {})], NOW) == 0
    assert session.calls == []


async def test_invalid_only_batch_is_quarantined_and_committed(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _RecordingSession(stale_rows=[_row("bad-1", None, invalid=True), _row("bad-2", None, invalid=True)])
    monkeypatch.setattr(async_job_recovery, "get_current_tenant", lambda: "t1")
    monkeypatch.setattr(
        async_job_recovery,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: _SessionContext(session))),
    )

    assert await recover_stale_async_jobs(tenant_id="t1") == 2

    assert len(session.calls) == 3
    assert "FOR UPDATE SKIP LOCKED" in session.calls[0]
    assert "abandonment_reason='invalid_metadata'" in session.calls[1]
    assert session.calls[2] == "commit"


async def test_empty_batch_commits_and_recovers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _RecordingSession()
    monkeypatch.setattr(
        async_job_recovery,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: _SessionContext(session))),
    )

    assert await recover_stale_async_jobs() == 0
    assert len(session.calls) == 2
    assert "FOR UPDATE SKIP LOCKED" in session.calls[0]
    assert session.calls[1] == "commit"


async def test_recovery_rejects_a_non_positive_limit_and_a_foreign_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(async_job_recovery, "get_current_tenant", lambda: "t1")
    with pytest.raises(ValueError, match="limit must be positive"):
        await recover_stale_async_jobs(limit=0)
    with pytest.raises(ValueError, match="active tenant database"):
        await recover_stale_async_jobs(tenant_id="t2")
