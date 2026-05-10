"""Unit tests pinning the parent-conversation ``updated_at`` bump on part inserts.

Both ``create_conversation_part`` and ``complete_execution_part_atomic`` must
issue an UPDATE on the parent ``conversations`` row in the same session as the
part write, so the sidebar's most-recently-active sort and the unread-dot
``last_read_at`` comparison see new-message activity (a pure INSERT on
``conversation_parts`` would leave the parent's ``onupdate=now()`` untouched).

These tests stub the session and capture every ``execute`` call to assert
the bump fires with the correct conversation_id.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from framework.database.base import ConversationPartData
from tests.utils.postgresql_helpers import make_postgresql_db


class _FakePartRow:
    """Stand-in for the ConversationPart ORM object."""

    def __init__(self, *, part_id: str, conversation_id: str) -> None:
        self.id = part_id
        self.conversation_id = conversation_id
        self.part_type = "agent"
        self.seq = 1
        self.content = "hi"
        self.enrichment_data = None
        self.call_id = part_id
        self.parent_call_id = None
        self.root_call_id = part_id
        self.tool_name = None
        self.input_data = None
        self.output_data = None
        self.error_info = None
        self.status = "completed"
        self.started_at = datetime(2026, 4, 26, 12, 0)
        self.completed_at = datetime(2026, 4, 26, 12, 0)
        self.duration_ms = 0
        self.replaced_at = None
        self.display_metadata = None
        self.extra_metadata = None
        self.feedback = None
        self.feedback_updated_at = None


class _CapturingSession:
    """Record every execute() call so tests can verify the parent bump fires."""

    def __init__(self, captured: list[dict[str, Any]], part_row: _FakePartRow | None) -> None:
        self._captured = captured
        self._part_row = part_row

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def add(self, obj):
        # Parts are created via ORM; stash for inspection if needed.
        self._captured.append({"op": "add", "obj": obj})

    async def execute(self, stmt, params=None):
        self._captured.append({"op": "execute", "stmt": stmt, "params": params})

        class _Result:
            def first(_self):
                return None

            def scalar_one_or_none(_self):
                return None

            def scalars(_self):
                class _Scalars:
                    def all(__self):
                        return []

                return _Scalars()

        return _Result()

    async def get(self, model, key):
        if self._part_row is not None and self._part_row.id == key:
            return self._part_row
        return None

    async def commit(self):
        self._captured.append({"op": "commit"})


class _SessionFactory:
    def __init__(self, captured: list[dict[str, Any]], part_row: _FakePartRow | None) -> None:
        self._captured = captured
        self._part_row = part_row

    def __call__(self):
        return _CapturingSession(self._captured, self._part_row)


class _SubAgentHistorySession:
    def __init__(self) -> None:
        self.execute_calls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params=None):
        self.execute_calls.append(str(stmt))
        if len(self.execute_calls) == 1:
            return SimpleNamespace(all=lambda: [("sub_call_shared",)])

        class _Scalars:
            def all(self):
                return []

        return SimpleNamespace(scalars=lambda: _Scalars())


class _SubAgentHistorySessionFactory:
    def __init__(self, session: _SubAgentHistorySession) -> None:
        self._session = session

    def __call__(self):
        return self._session


def _bump_executes(captured: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find UPDATE-on-conversations executes captured during the test."""
    bumps: list[dict[str, Any]] = []
    for entry in captured:
        if entry.get("op") != "execute":
            continue
        sql = str(entry["stmt"])
        if "UPDATE conversations" in sql and "updated_at" in sql:
            bumps.append(entry)
    return bumps


def _replay_version_executes(captured: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bumps: list[dict[str, Any]] = []
    for entry in captured:
        if entry.get("op") != "execute":
            continue
        sql = str(entry["stmt"])
        if "UPDATE conversations" in sql and "replay_version = replay_version + 1" in sql:
            bumps.append(entry)
    return bumps


@pytest.mark.asyncio
async def test_create_conversation_part_bumps_parent_updated_at():
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    part = ConversationPartData(
        id="part_1",
        conversation_id="conv_target",
        part_type="agent",
        seq=1,
        content="hello",
        status="completed",
    )
    await db.create_conversation_part(part)

    bumps = _bump_executes(captured)
    assert len(bumps) == 1, f"Expected exactly one parent bump, captured: {captured}"
    bump = bumps[0]
    assert bump["params"]["conversation_id"] == "conv_target"
    assert isinstance(bump["params"]["now"], datetime)
    assert len(_replay_version_executes(captured)) == 1
    # Bump must commit alongside the part insert.
    assert any(e.get("op") == "commit" for e in captured)


@pytest.mark.asyncio
async def test_complete_execution_part_atomic_bumps_parent_updated_at():
    captured: list[dict[str, Any]] = []
    request_row = _FakePartRow(part_id="call_1", conversation_id="conv_atomic")
    request_row.part_type = "tool_request"
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=request_row)

    await db.complete_execution_part_atomic(
        request_part_id="call_1",
        response_part_id="call_1__response",
        request_updates={"status": "completed"},
        response_updates={"status": "completed"},
    )

    added_rows = [entry["obj"] for entry in captured if entry.get("op") == "add"]
    assert len(added_rows) == 1
    response_row = added_rows[0]
    assert response_row.id == "call_1__response"
    assert response_row.conversation_id == "conv_atomic"
    assert response_row.part_type == "tool_response"
    assert response_row.seq == request_row.seq
    assert response_row.call_id == request_row.call_id
    assert response_row.parent_call_id == request_row.parent_call_id
    assert response_row.root_call_id == request_row.root_call_id
    assert response_row.tool_name == request_row.tool_name

    bumps = _bump_executes(captured)
    assert len(bumps) == 1, f"Expected exactly one parent bump, captured: {captured}"
    bump = bumps[0]
    assert bump["params"]["conversation_id"] == "conv_atomic"
    assert isinstance(bump["params"]["now"], datetime)
    assert len(_replay_version_executes(captured)) == 1


@pytest.mark.asyncio
async def test_complete_execution_part_atomic_copies_replaced_at_to_new_response():
    captured: list[dict[str, Any]] = []
    request_row = _FakePartRow(part_id="call_replaced", conversation_id="conv_atomic")
    request_row.part_type = "tool_request"
    request_row.replaced_at = datetime(2026, 4, 26, 12, 30)
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=request_row)

    await db.complete_execution_part_atomic(
        request_part_id="call_replaced",
        response_part_id="call_replaced__response",
        request_updates={"status": "completed"},
        response_updates={"status": "completed"},
    )

    added_rows = [entry["obj"] for entry in captured if entry.get("op") == "add"]
    assert len(added_rows) == 1
    response_row = added_rows[0]
    assert response_row.id == "call_replaced__response"
    assert response_row.replaced_at == request_row.replaced_at


@pytest.mark.asyncio
async def test_update_conversation_part_can_bump_parent_updated_at():
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_1", conversation_id="conv_update")
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await db.update_conversation_part(
        "part_1",
        {"content": "new checkpoint", "status": "completed"},
        touch_conversation=True,
    )

    bumps = _bump_executes(captured)
    assert len(bumps) == 1, f"Expected exactly one parent bump, captured: {captured}"
    bump = bumps[0]
    assert bump["params"]["conversation_id"] == "conv_update"
    assert isinstance(bump["params"]["now"], datetime)
    assert len(_replay_version_executes(captured)) == 1


@pytest.mark.asyncio
async def test_update_conversation_part_without_touch_still_bumps_replay_version():
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_1", conversation_id="conv_update")
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await db.update_conversation_part(
        "part_1",
        {"content": "stream checkpoint", "status": "streaming"},
        touch_conversation=False,
    )

    assert _bump_executes(captured) == []
    replay_bumps = _replay_version_executes(captured)
    assert len(replay_bumps) == 1
    assert replay_bumps[0]["params"]["conversation_id"] == "conv_update"


@pytest.mark.asyncio
async def test_get_sub_agent_history_filters_children_by_conversation_id():
    session = _SubAgentHistorySession()
    db = make_postgresql_db()
    db._async_session_factory = _SubAgentHistorySessionFactory(session)

    await db.get_sub_agent_history_parts("conv_target", "RecordsAgent", before_seq=10)

    assert len(session.execute_calls) == 2
    child_query = session.execute_calls[1]
    assert "conversation_parts.conversation_id" in child_query
    assert "conversation_parts.parent_call_id IN" in child_query
