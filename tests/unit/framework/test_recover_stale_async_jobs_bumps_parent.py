"""Unit tests pinning stale-async-job recovery's parent wake behavior."""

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


class _ScalarResult:
    def __init__(self, value: Any) -> None:
        self._value = value
        self.rowcount = 1

    def fetchall(self) -> list[Any]:
        return []

    def fetchone(self) -> Any | None:
        return None

    def scalar_one(self) -> Any:
        return self._value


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


def _item_row(
    status: str,
    *,
    job_id: str = "job-1",
    result: Any = None,
    error: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(job_id=job_id, status=status, result=result, error=error)


def _request_part_row(
    *,
    part_id: str = "call_abc",
    conversation_id: str = "conv_target",
    call_id: str = "call_abc",
    part_type: str = "tool_request",
    tool_name: str = "my_tool",
    started_at: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=part_id,
        conversation_id=conversation_id,
        part_type=part_type,
        call_id=call_id,
        parent_call_id=None,
        root_call_id=call_id,
        tool_name=tool_name,
        started_at=started_at or datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
    )


@pytest.mark.asyncio
async def test_recover_stale_async_jobs_bumps_parent_when_writing_response_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Completed stale tool jobs delegate response persistence to the shared
    execution completion path and enqueue a durable parent follow-up."""
    tenant_id = "tenant_a"
    conversation_id = "conv_target"
    tool_call_id = "call_abc"
    job_metadata = {
        "operation": "tool_async",
        "tenant_id": tenant_id,
        "config": {
            "tool_call_id": tool_call_id,
            "conversation_id": "conv_stale_metadata",
            "tool_name": "my_tool",
        },
    }
    stale_row = _stale_job_row(metadata=job_metadata)

    # Result scripting in the order the recovery code dispatches:
    #   1. SELECT stale_jobs                       -> [stale_row]
    #   2. SELECT batch_job_items                  -> [completed item with saved result]
    #   3. UPDATE batch_jobs ... terminal          -> rowcount=1
    #   4. SELECT conversation_parts (request_row) -> request_part_row
    #   5. INSERT INTO persistence_outbox          -> outbox id
    results: list[Any] = [
        _RowsResult([stale_row]),  # SELECT stale_jobs
        _RowsResult([_item_row("completed", result={"answer": "done"})]),  # SELECT batch_job_items
        _RowsResult([SimpleNamespace(id="job-1")]),  # UPDATE batch_jobs terminal
        _RowsResult([_request_part_row(conversation_id=conversation_id, call_id=tool_call_id)]),  # SELECT request_row
        _ScalarResult("outbox_1"),  # INSERT persistence_outbox
    ]
    session = _ScriptedSession(results)
    notifications: list[tuple[str, str | None, bool]] = []
    scheduled_outbox: list[tuple[str, str, dict[str, Any]]] = []
    completed_parts: list[dict[str, Any]] = []

    async def _notify(conversation_id: str, *, tenant_id: str | None = None) -> None:
        notifications.append((conversation_id, tenant_id, session.committed))

    async def _complete_execution_part(**kwargs: Any) -> SimpleNamespace:
        completed_parts.append(kwargs)
        return SimpleNamespace(id=f"{kwargs['part_id']}__response")

    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))
    monkeypatch.setattr(job_store.ExecutionService, "complete_execution_part", _complete_execution_part)
    monkeypatch.setattr(job_store, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(
        job_store,
        "schedule_outbox_apply",
        lambda outbox_id, handler, payload: scheduled_outbox.append((outbox_id, handler, payload)),
    )

    recovered = await job_store.recover_stale_async_jobs(tenant_id=tenant_id, stale_after_seconds=10)

    assert recovered == 1
    assert session.committed is True
    assert completed_parts == [
        {
            "part_id": tool_call_id,
            "output_data": {"answer": "done"},
            "error_info": None,
            "status": "completed",
            "extra_metadata": None,
            "session": session,
        }
    ]
    assert notifications == [(conversation_id, tenant_id, True)]
    assert scheduled_outbox == [
        (
            "outbox_1",
            job_store.HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP,
            {
                "job_id": "job-1",
                "conversation_id": conversation_id,
                "role": "tool",
                "tool_name": "my_tool",
                "tool_call_id": tool_call_id,
                "success": True,
                "result": {"answer": "done"},
                "trigger_type": "background_tool",
                "trigger_display": "Background tool completed",
            },
        )
    ]
    assert not any("INSERT INTO conversation_parts" in str(entry["stmt"]) for entry in session.calls)


@pytest.mark.asyncio
async def test_recover_stale_async_jobs_skips_bump_when_no_response_part_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-request rows keep the legacy status update and skip follow-up delivery."""
    job_metadata = {
        "operation": "tool_async",
        "tenant_id": "tenant_a",
        "config": {
            "tool_call_id": "call_abc",
            "conversation_id": "conv_target",
            "tool_name": "my_tool",
        },
    }
    stale_row = _stale_job_row(metadata=job_metadata)

    results: list[Any] = [
        _RowsResult([stale_row]),
        _RowsResult([_item_row("completed", result={"answer": "done"})]),
        _RowsResult([SimpleNamespace(id="job-1")]),
        _RowsResult([_request_part_row(part_type="agent")]),  # non-request part
        _EmptyResult(),  # UPDATE conversation_parts status
    ]
    session = _ScriptedSession(results)
    notifications: list[str] = []
    complete_execution_part = AsyncMock()

    async def _notify(conversation_id: str, *, tenant_id: str | None = None) -> None:
        _ = tenant_id
        notifications.append(conversation_id)

    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))
    monkeypatch.setattr(job_store.ExecutionService, "complete_execution_part", complete_execution_part)
    monkeypatch.setattr(job_store, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(job_store, "schedule_outbox_apply", lambda *_args: None)

    recovered = await job_store.recover_stale_async_jobs(tenant_id="tenant_a", stale_after_seconds=10)

    assert recovered == 1  # job itself was reconciled, just no response row needed
    assert session.committed is True
    complete_execution_part.assert_not_awaited()
    assert notifications == []


@pytest.mark.asyncio
async def test_recover_stale_async_jobs_enqueues_failure_follow_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = "tenant_a"
    conversation_id = "conv_target"
    tool_call_id = "call_abc"
    job_metadata = {
        "operation": "sub_agent_async",
        "tenant_id": tenant_id,
        "config": {
            "tool_call_id": tool_call_id,
            "conversation_id": "conv_stale_metadata",
            "tool_name": "ResearchAgent",
        },
    }
    stale_row = _stale_job_row(metadata=job_metadata)
    results: list[Any] = [
        _RowsResult([stale_row]),
        _RowsResult([_item_row("failed", error="worker died mid-run")]),
        _RowsResult([SimpleNamespace(id="job-1")]),
        _RowsResult(
            [
                _request_part_row(
                    conversation_id=conversation_id,
                    call_id=tool_call_id,
                    part_type="sub_agent_request",
                    tool_name="ResearchAgent",
                )
            ]
        ),
        _ScalarResult("outbox_2"),
    ]
    session = _ScriptedSession(results)
    scheduled_outbox: list[tuple[str, str, dict[str, Any]]] = []
    completed_parts: list[dict[str, Any]] = []

    async def _complete_execution_part(**kwargs: Any) -> SimpleNamespace:
        completed_parts.append(kwargs)
        return SimpleNamespace(id=f"{kwargs['part_id']}__response")

    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))
    monkeypatch.setattr(job_store.ExecutionService, "complete_execution_part", _complete_execution_part)
    monkeypatch.setattr(job_store, "notify_conversation_stream_changed", AsyncMock())
    monkeypatch.setattr(
        job_store,
        "schedule_outbox_apply",
        lambda outbox_id, handler, payload: scheduled_outbox.append((outbox_id, handler, payload)),
    )

    recovered = await job_store.recover_stale_async_jobs(tenant_id=tenant_id, stale_after_seconds=10)

    assert recovered == 1
    assert completed_parts == [
        {
            "part_id": tool_call_id,
            "output_data": {
                "error_message": "worker died mid-run",
                "error_type": "RecoveredStaleAsyncJob",
            },
            "error_info": {
                "error_message": "worker died mid-run",
                "error_type": "RecoveredStaleAsyncJob",
            },
            "status": "failed",
            "extra_metadata": None,
            "session": session,
        }
    ]
    assert scheduled_outbox == [
        (
            "outbox_2",
            job_store.HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP,
            {
                "job_id": "job-1",
                "conversation_id": conversation_id,
                "role": "sub-agent",
                "tool_name": "ResearchAgent",
                "tool_call_id": tool_call_id,
                "success": False,
                "result": {
                    "error_message": "worker died mid-run",
                    "error_type": "RecoveredStaleAsyncJob",
                },
                "trigger_type": "background_sub_agent",
                "trigger_display": "Background sub-agent completed",
            },
        )
    ]


@pytest.mark.asyncio
async def test_recover_stale_async_jobs_drops_invalid_persisted_terminal_outcome_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = "tenant_a"
    tool_call_id = "call_abc"
    job_metadata = {
        "operation": "tool_async",
        "tenant_id": tenant_id,
        "config": {
            "tool_call_id": tool_call_id,
            "conversation_id": "conv_target",
            "tool_name": "my_tool",
        },
    }
    stale_row = _stale_job_row(metadata=job_metadata)
    results: list[Any] = [
        _RowsResult([stale_row]),
        _RowsResult([_item_row("completed", result={"terminal_outcome": "legacy_vendor_value", "answer": "done"})]),
        _RowsResult([SimpleNamespace(id="job-1")]),
        _RowsResult([_request_part_row(call_id=tool_call_id)]),
        _ScalarResult("outbox_3"),
    ]
    session = _ScriptedSession(results)
    completed_parts: list[dict[str, Any]] = []

    async def _complete_execution_part(**kwargs: Any) -> SimpleNamespace:
        completed_parts.append(kwargs)
        return SimpleNamespace(id=f"{kwargs['part_id']}__response")

    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))
    monkeypatch.setattr(job_store.ExecutionService, "complete_execution_part", _complete_execution_part)
    monkeypatch.setattr(job_store, "notify_conversation_stream_changed", AsyncMock())
    monkeypatch.setattr(job_store, "schedule_outbox_apply", lambda *_args: None)

    recovered = await job_store.recover_stale_async_jobs(tenant_id=tenant_id, stale_after_seconds=10)

    assert recovered == 1
    assert completed_parts == [
        {
            "part_id": tool_call_id,
            "output_data": {"terminal_outcome": "legacy_vendor_value", "answer": "done"},
            "error_info": None,
            "status": "completed",
            "extra_metadata": None,
            "session": session,
        }
    ]
