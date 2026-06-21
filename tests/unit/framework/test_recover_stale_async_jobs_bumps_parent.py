"""Unit tests pinning the parent-conversation bump on stale-async-job recovery.

When ``recover_stale_async_jobs`` materializes a tool/sub_agent response row
for a stale job, it must issue the same monotonic-clamp
``UPDATE conversations SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now),
       replay_version = replay_version + 1``
that ``create_conversation_part`` does. Otherwise:

* the sidebar's most-recently-active sort doesn't update;
* SSE clients don't see ``replay_version`` tick and miss the auto-refresh;
* a concurrent visible-part write committing during recovery can drag
  ``updated_at`` backwards (naked ``:now`` SET).

The response row materialized here is a tool/sub_agent response (not
user-visible), so ``last_message_at`` is intentionally not touched.

These tests drive a fake session that captures every SQL statement so we can
assert the bump fires alongside the response-part INSERT.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.batch import job_store

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _EmptyResult:
    def fetchall(self) -> list[Any]:
        return []

    def fetchone(self) -> Any | None:
        return None

    @property
    def rowcount(self) -> int:
        return 0


class _RowcountResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount

    def fetchall(self) -> list[Any]:
        return []

    def fetchone(self) -> Any | None:
        return None


class _RowsResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows
        self.rowcount = len(rows)

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def fetchone(self) -> Any | None:
        return self._rows[0] if self._rows else None


class _ScriptedSession:
    """Pop scripted SQL results in dispatch order and capture every call."""

    def __init__(self, results: list[Any]) -> None:
        self._results = results
        self.calls: list[dict[str, Any]] = []
        self.committed = False
        self.rolled_back = False

    async def __aenter__(self) -> _ScriptedSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        self.calls.append({"stmt": stmt, "params": params or {}})
        if not self._results:
            return _EmptyResult()
        return self._results.pop(0)

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class _FakeDatabase:
    def __init__(self, session: _ScriptedSession) -> None:
        self._session = session

    def async_session_factory(self) -> _ScriptedSession:
        return self._session


def _stale_job_row(
    *,
    job_id: str = "job-1",
    total_items: int = 1,
    metadata: dict[str, Any] | None = None,
    started_at: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=job_id,
        total_items=total_items,
        metadata=json.dumps(metadata or {}),
        started_at=started_at or datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
    )


def _item_row(status: str) -> SimpleNamespace:
    return SimpleNamespace(status=status)


def _request_part_row(
    *,
    conversation_id: str = "conv_target",
    call_id: str = "call_abc",
    part_type: str = "tool_request",
    tool_name: str = "my_tool",
    started_at: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        conversation_id=conversation_id,
        part_type=part_type,
        call_id=call_id,
        parent_call_id=None,
        root_call_id=call_id,
        tool_name=tool_name,
        started_at=started_at or datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
    )


def _bump_executes(captured: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bumps: list[dict[str, Any]] = []
    for entry in captured:
        sql = str(entry["stmt"])
        if "UPDATE conversations" in sql and "updated_at" in sql and "replay_version" in sql:
            bumps.append(entry)
    return bumps


@pytest.mark.asyncio
async def test_recover_stale_async_jobs_bumps_parent_when_writing_response_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale tool job that completes must bump ``conversations.updated_at`` /
    ``replay_version`` after the response-part INSERT — mirrors what
    ``create_conversation_part`` does on the happy path so the sidebar
    sort and SSE replay tick still fire on recovery."""
    tenant_id = "tenant_a"
    conversation_id = "conv_target"
    tool_call_id = "call_abc"
    job_metadata = {
        "operation": "tool_async",
        "tenant_id": tenant_id,
        "config": {
            "tool_call_id": tool_call_id,
            "conversation_id": conversation_id,
        },
    }
    stale_row = _stale_job_row(metadata=job_metadata)

    # Result scripting in the order the recovery code dispatches:
    #   1. SELECT stale_jobs                              -> [stale_row]
    #   2. SELECT batch_job_items                         -> [completed item]
    #   3. UPDATE batch_jobs ... terminal               -> rowcount=1
    #   4. UPDATE conversation_parts ... status          -> ()
    #   5. SELECT conversation_parts (request_row)        -> request_part_row
    #   6. UPDATE conversations next_conversation_part_seq -> reserved seq=42
    #   7. INSERT INTO conversation_parts (response row) -> ()
    #   8. UPDATE conversations updated_at + replay      -> rowcount=1  <-- under test
    results: list[Any] = [
        _RowsResult([stale_row]),  # SELECT stale_jobs
        _RowsResult([_item_row("completed")]),  # SELECT batch_job_items
        _RowcountResult(1),  # UPDATE batch_jobs terminal
        _EmptyResult(),  # UPDATE conversation_parts status
        _RowsResult([_request_part_row(conversation_id=conversation_id, call_id=tool_call_id)]),  # SELECT request_row
        _RowsResult([SimpleNamespace(reserved_seq=42)]),  # UPDATE conversations seq RETURNING
        _EmptyResult(),  # INSERT conversation_parts response
        _RowcountResult(1),  # UPDATE conversations updated_at + replay_version
    ]
    session = _ScriptedSession(results)
    notifications: list[tuple[str, str | None, bool]] = []

    async def _notify(conversation_id: str, *, tenant_id: str | None = None) -> None:
        notifications.append((conversation_id, tenant_id, session.committed))

    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))
    monkeypatch.setattr(job_store, "notify_conversation_stream_changed", _notify)

    recovered = await job_store.recover_stale_async_jobs(tenant_id=tenant_id, stale_after_seconds=10)

    assert recovered == 1
    assert session.committed is True
    assert notifications == [(conversation_id, tenant_id, True)]

    bumps = _bump_executes(session.calls)
    assert len(bumps) == 1, f"Expected exactly one parent updated_at + replay_version bump, calls: {session.calls}"

    bump = bumps[0]
    assert bump["params"]["conversation_id"] == conversation_id
    assert isinstance(bump["params"]["now"], datetime)

    # The bump must wrap ``updated_at`` in ``GREATEST(COALESCE(..., epoch), :now)``
    # so a concurrent visible-part commit landing during recovery can never
    # drag the column backwards (mirrors ``create_conversation_part``).
    # The response row materialized here is a tool/sub_agent response — not
    # user-visible — so ``last_message_at`` is intentionally not touched.
    sql = str(bump["stmt"])
    assert "GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now)" in sql
    assert "last_message_at" not in sql

    insert_call = next(entry for entry in session.calls if "INSERT INTO conversation_parts" in str(entry["stmt"]))
    insert_sql = str(insert_call["stmt"])
    assert "'{}'::jsonb" in insert_sql
    assert "display_metadata" in insert_sql
    assert "extra_metadata" in insert_sql

    # And the bump must be issued *after* the INSERT of the response part so a
    # mid-recovery crash never leaves a dangling response without the sort tick.
    insert_index = next(
        idx for idx, entry in enumerate(session.calls) if "INSERT INTO conversation_parts" in str(entry["stmt"])
    )
    bump_index = session.calls.index(bump)
    assert bump_index > insert_index


@pytest.mark.asyncio
async def test_recover_stale_async_jobs_skips_bump_when_no_response_part_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the request row isn't an execution-request type, no response part is
    written and therefore no parent bump should fire either — the sidebar tick
    is only earned when an actual conversation_part is materialized."""
    job_metadata = {
        "operation": "tool_async",
        "tenant_id": "tenant_a",
        "config": {
            "tool_call_id": "call_abc",
            "conversation_id": "conv_target",
        },
    }
    stale_row = _stale_job_row(metadata=job_metadata)

    # Same script through step 5, but step 5 returns a non-execution-request
    # part type — the recovery code short-circuits, no INSERT, no bump.
    results: list[Any] = [
        _RowsResult([stale_row]),
        _RowsResult([_item_row("completed")]),
        _RowcountResult(1),
        _EmptyResult(),
        _RowsResult([_request_part_row(part_type="agent")]),  # non-request part
    ]
    session = _ScriptedSession(results)
    notifications: list[str] = []

    async def _notify(conversation_id: str, *, tenant_id: str | None = None) -> None:
        _ = tenant_id
        notifications.append(conversation_id)

    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))
    monkeypatch.setattr(job_store, "notify_conversation_stream_changed", _notify)

    recovered = await job_store.recover_stale_async_jobs(tenant_id="tenant_a", stale_after_seconds=10)

    assert recovered == 1  # job itself was reconciled, just no response row needed
    assert session.committed is True
    assert _bump_executes(session.calls) == []
    assert notifications == []
