"""``duration_ms`` must measure the work, not the wait in front of the write.

A ``conversation_parts`` row's ``duration_ms`` is derived by
``complete_execution_part_atomic`` from ``completed_at - started_at``. Both ends
are only trustworthy if they are captured when the work happened rather than
when a deferred writer got round to the row. Two producers got that wrong:

* **Direct tool runs** outbox their completion. The apply is fire-and-forget and
  a failed apply is retried by the outbox worker on exponential backoff, so the
  handler's own clock is "whenever the queue drained" — not "when the tool
  finished".
* **Non-blocking (background) tools and sub-agents** write their request row at
  *dispatch*. The batch worker claims the job on its next poll, and defers it
  entirely while background task capacity is full, so the row's ``started_at``
  was queue-entry time and every background execution's duration was the wait
  plus the work.

Each fix is tested by driving the real producer, and then by holding the work
fixed while growing the wait: a correct ``duration_ms`` does not move.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.endpoints import direct_runs
from framework.batch import processor
from framework.batch.processor import _execute_background_job
from framework.models.executable import Event, EventType
from framework.services.execution_contract import build_execution_part_id
from framework.services.execution_service import ExecutionService
from framework.services.outbox_handlers import _complete_execution_part
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.utils.postgresql_helpers import make_postgresql_db

pytestmark = pytest.mark.unit

CONVERSATION_ID = "conv_duration"
TOOL_CALL_ID = "call_duration"
PART_ID = build_execution_part_id(CONVERSATION_ID, TOOL_CALL_ID)

# A tool that is dispatched at DISPATCHED_AT, actually starts at RUN_STARTED_AT
# and finishes at FINISHED_AT: 300ms of queue wait in front of 250ms of work.
DISPATCHED_AT = datetime(2026, 8, 8, 12, 0, 0)
RUN_STARTED_AT = datetime(2026, 8, 8, 12, 0, 0, 300_000)
FINISHED_AT = datetime(2026, 8, 8, 12, 0, 0, 550_000)
WORK_MS = 250
QUEUE_WAIT_MS = 300


@pytest.fixture(autouse=True)
def _mock_owned_writer_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    # This fake row store owns timing, not admission/claim authority; the real
    # duration integration flow exercises the corresponding persistence fences.
    monkeypatch.setattr("framework.services.response_write_fences.fence_part_writer_in_session", AsyncMock())
    monkeypatch.setattr("framework.services.response_write_fences.fence_execution_completion_in_session", AsyncMock())
    monkeypatch.setattr("framework.database._conversation_parts_mixin._fence_root_turn", AsyncMock())


class _FakePartRow:
    """Stand-in for the ``ConversationPart`` ORM row the real DB code mutates.

    Kept deliberately complete: the production code under test reads and writes
    these attributes directly, and a row missing one silently takes a different
    branch (``hasattr`` guards skip unknown update keys) instead of failing.
    """

    def __init__(self, *, part_id: str, part_type: str, status: str, started_at: datetime | None) -> None:
        self.id = part_id
        self.conversation_id = CONVERSATION_ID
        self.part_type = part_type
        self.seq = 1
        self.content = None
        self.enrichment_data = None
        self.call_id = TOOL_CALL_ID
        self.parent_call_id = None
        self.root_call_id = TOOL_CALL_ID
        self.tool_name = "background_tool"
        self.input_data = {}
        self.output_data = None
        self.error_info = None
        self.status = status
        self.started_at = started_at
        self.completed_at = None
        self.duration_ms = None
        self.replaced_at = None
        self.display_metadata = {}
        self.extra_metadata = {}
        self.feedback = None
        self.feedback_updated_at = None
        self.reflection_forced_final = None
        self.reflection_rejected_count = None


class _FakeSession:
    """Enough of an ``AsyncSession`` for the real conversation-part write paths."""

    def __init__(self, rows: dict[str, _FakePartRow]) -> None:
        self._rows = rows

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False

    def add(self, obj: Any) -> None:
        self._rows[obj.id] = obj

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        sql = str(stmt)
        if "SELECT conversation_parts.conversation_id" in sql:
            lookup_id = next(iter(stmt.compile().params.values()), None)
            row = self._rows.get(lookup_id)
            conversation_id = row.conversation_id if row is not None else None
            return SimpleNamespace(scalar_one_or_none=lambda: conversation_id)
        if "SELECT conversation_parts.id" in sql:
            lookup_id = next(iter(stmt.compile().params.values()), None)
            return SimpleNamespace(scalar_one_or_none=lambda: self._rows.get(lookup_id))
        first_row = None
        if "RETURNING next_conversation_part_seq - :block_size AS start_seq" in sql:
            first_row = SimpleNamespace(start_seq=2)
        elif "RETURNING next_conversation_part_seq - 1 AS seq" in sql:
            first_row = SimpleNamespace(seq=2)
        return SimpleNamespace(
            first=lambda: first_row,
            scalar_one_or_none=lambda: None,
            mappings=lambda: SimpleNamespace(all=lambda: []),
        )

    async def get(self, _model: Any, key: str, **_kwargs: Any) -> _FakePartRow | None:
        return self._rows.get(key)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


def _database_over(rows: dict[str, _FakePartRow]) -> Any:
    """A real ``PostgreSQLDatabase`` whose sessions are backed by ``rows``.

    The duration arithmetic under test lives in
    ``complete_execution_part_atomic``; stubbing the database out would test a
    reimplementation of it instead.
    """
    db = make_postgresql_db()
    db._async_session_factory = lambda: _FakeSession(rows)
    return db


def _install_database(monkeypatch: pytest.MonkeyPatch, rows: dict[str, _FakePartRow]) -> None:
    db = _database_over(rows)

    async def _get_database() -> Any:
        return db

    monkeypatch.setattr("framework.services.execution_service.get_database", _get_database)
    monkeypatch.setattr("framework.database._conversation_parts_mixin.notify_conversation_stream_changed", AsyncMock())


def _tool_request_row(*, status: str, started_at: datetime | None) -> dict[str, _FakePartRow]:
    return {
        PART_ID: _FakePartRow(
            part_id=PART_ID,
            part_type="tool_request",
            status=status,
            started_at=started_at,
        )
    }


# ── direct tool runs: the outbox must not date the completion ──


async def _drive_direct_tool_stream(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Run one tool's event stream through the real direct-run persisting wrapper."""
    payloads: list[dict[str, Any]] = []

    async def _fake_enqueue(handler_name: str, payload: dict[str, Any], **_kwargs: Any) -> str:
        payloads.append({"handler": handler_name, **payload})
        return "outbox_row"

    monkeypatch.setattr(direct_runs, "enqueue_outbox", _fake_enqueue)

    async def _tool_events():
        yield Event.end(call_id=TOOL_CALL_ID, result={"ok": True})

    stream = direct_runs._direct_tool_persisting_stream(
        event_generator=_tool_events(),
        conversation_id=CONVERSATION_ID,
        call_id=TOOL_CALL_ID,
        execution_part_started=True,
    )
    forwarded = [event async for event in stream]

    # Faithfulness guard: the wrapper only records a completion when it sees the
    # terminal event. A stub that never reaches END would leave every assertion
    # below vacuous while the test still passed.
    assert [event.type for event in forwarded] == [EventType.END], (
        f"the terminal event never reached the wrapper: {[event.type for event in forwarded]}"
    )
    return payloads


@pytest.mark.asyncio
async def test_direct_tool_completion_carries_the_producer_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The endpoint stamps the instant it saw the tool finish, on the real clock."""
    before = datetime.utcnow() - timedelta(seconds=1)
    payloads = await _drive_direct_tool_stream(monkeypatch)
    after = datetime.utcnow() + timedelta(seconds=1)

    completions = [payload for payload in payloads if payload["handler"] == "complete_execution_part"]
    assert completions, f"no completion was outboxed; saw {[payload['handler'] for payload in payloads]}"

    stamped = completions[0].get("completed_at")
    assert stamped is not None, "completion carries no timestamp, so the outbox worker will stamp apply time"
    assert before <= datetime.fromisoformat(stamped) <= after


@pytest.mark.asyncio
async def test_direct_tool_duration_ignores_however_long_the_outbox_took(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the work fixed, grow the outbox lag: the recorded duration must not move.

    This is the defect stated directly. The payload produced by the endpoint is
    applied by the real outbox handler against the real completion path, with
    the handler's fallback clock parked an hour after the tool finished.
    """
    monkeypatch.setattr(direct_runs, "utc_now_naive", lambda: FINISHED_AT)
    payloads = await _drive_direct_tool_stream(monkeypatch)
    completion = next(payload for payload in payloads if payload["handler"] == "complete_execution_part")

    durations: list[int | None] = []
    for outbox_lag in (timedelta(milliseconds=5), timedelta(hours=1)):
        rows = _tool_request_row(status="running", started_at=RUN_STARTED_AT)
        _install_database(monkeypatch, rows)
        monkeypatch.setattr(
            "framework.services.execution_service.utc_now_naive",
            lambda lag=outbox_lag: FINISHED_AT + lag,
        )
        await _complete_execution_part({key: value for key, value in completion.items() if key != "handler"})
        durations.append(rows[PART_ID].duration_ms)

    assert durations == [WORK_MS, WORK_MS], f"outbox lag leaked into the tool's duration: {durations}"


# ── background tools: the queue wait is named, not folded into the work ──


async def _drive_background_job(monkeypatch: pytest.MonkeyPatch, rows: dict[str, _FakePartRow]) -> dict[str, Any]:
    """Run one background job through the real ``_execute_background_job``."""
    _install_database(monkeypatch, rows)
    monkeypatch.setattr(processor, "utc_now_naive", lambda: RUN_STARTED_AT)
    monkeypatch.setattr(processor, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(
        processor,
        "_await_background_runner_result",
        AsyncMock(return_value=({"ok": True}, "completed", {})),
    )
    monkeypatch.setattr(processor, "save_results", AsyncMock())
    monkeypatch.setattr(processor, "deregister_call", AsyncMock())

    finalized: list[dict[str, Any]] = []

    async def _finalize_background_job(**kwargs: Any) -> None:
        finalized.append(kwargs)

    monkeypatch.setattr(processor, "_finalize_background_job", _finalize_background_job)

    await _execute_background_job(
        job_id="job_duration",
        runner=object(),
        role="tool",
        tool_call_id=TOOL_CALL_ID,
        tool_name="background_tool",
        conversation_id=CONVERSATION_ID,
        root_call_id="root_1",
        cancellation_token=asyncio.Event(),
        timeout_seconds=30,
    )

    # Faithfulness guard: everything below is about a job that ran to a
    # successful finish. A job that bailed at ``mark_processing`` would skip the
    # start-stamp entirely and leave the assertions covering nothing.
    assert len(finalized) == 1, f"the job never reached finalization: {finalized}"
    assert finalized[0]["terminal_status"] == "completed", finalized[0]
    assert finalized[0]["success"] is True, finalized[0]
    return finalized[0]


@pytest.mark.asyncio
async def test_background_job_start_is_when_it_started_not_when_it_was_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker restamps the request row when it claims the job, and names the wait."""
    rows = _tool_request_row(status="queued", started_at=DISPATCHED_AT)
    await _drive_background_job(monkeypatch, rows)

    row = rows[PART_ID]
    assert row.status == "running"
    assert row.started_at == RUN_STARTED_AT, "the row still carries dispatch time, so the wait is inside the duration"
    assert row.extra_metadata["queued_at"] == DISPATCHED_AT.isoformat()
    assert row.extra_metadata["queued_ms"] == QUEUE_WAIT_MS


@pytest.mark.asyncio
async def test_background_job_restamp_preserves_the_rows_dispatch_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The turn's reasoning payload rides on this row; the restamp must not drop it."""
    rows = _tool_request_row(status="queued", started_at=DISPATCHED_AT)
    rows[PART_ID].extra_metadata = {"thought_signature": "sig_abc"}
    await _drive_background_job(monkeypatch, rows)

    assert rows[PART_ID].extra_metadata["thought_signature"] == "sig_abc"


@pytest.mark.asyncio
async def test_background_job_leaves_a_settled_row_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row cancelled while its job was still claimable keeps its finished duration.

    Cancellation writes ``cancelled`` + ``completed_at`` straight onto the
    request row. Restamping ``started_at`` afterwards would rewrite the
    duration of an execution that is already over.
    """
    rows = _tool_request_row(status="cancelled", started_at=DISPATCHED_AT)
    rows[PART_ID].completed_at = FINISHED_AT
    await _drive_background_job(monkeypatch, rows)

    row = rows[PART_ID]
    assert row.status == "cancelled"
    assert row.started_at == DISPATCHED_AT
    assert "queued_ms" not in row.extra_metadata


@pytest.mark.asyncio
async def test_background_job_duration_ignores_however_long_it_waited(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the work fixed, grow the queue wait: the recorded duration must not move.

    The batch worker defers a queued job while background capacity is full, so
    this wait has no upper bound. Only ``queued_ms`` may grow with it.
    """
    durations: list[int | None] = []
    queue_waits: list[int] = []
    for queue_wait in (timedelta(milliseconds=QUEUE_WAIT_MS), timedelta(hours=1)):
        rows = _tool_request_row(status="queued", started_at=RUN_STARTED_AT - queue_wait)
        await _drive_background_job(monkeypatch, rows)
        # The start side is the producer's; the completion is the same call
        # ``_finalize_background_job`` makes once the runner returns, and it
        # reaches the real duration arithmetic in
        # ``complete_execution_part_atomic``.
        await ExecutionService.complete_execution_part(
            part_id=PART_ID,
            output_data={"ok": True},
            status="completed",
            completed_at=FINISHED_AT,
        )
        durations.append(rows[PART_ID].duration_ms)
        queue_waits.append(rows[PART_ID].extra_metadata["queued_ms"])

    assert durations == [WORK_MS, WORK_MS], f"queue wait leaked into the tool's duration: {durations}"
    assert queue_waits == [QUEUE_WAIT_MS, 3_600_000], f"the wait was discarded rather than named: {queue_waits}"
