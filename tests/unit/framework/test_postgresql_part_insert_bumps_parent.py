"""Unit tests pinning the parent-conversation ``updated_at`` bump on part inserts.

Both ``create_conversation_part`` and ``complete_execution_part_atomic`` must
issue an UPDATE on the parent ``conversations`` row in the same session as the
part write, so the sidebar's most-recently-active sort sees new-message
activity (a pure INSERT on ``conversation_parts`` would leave the parent's
``onupdate=now()`` untouched).

The same UPDATE also conditionally bumps ``last_message_at`` — only when the
part is user-visible (user message or top-level final assistant text) — so
the SPA's unread blue-dot ignores tool/system/sub-agent churn.

These tests stub the session and capture every ``execute`` call to assert
the bump fires with the correct conversation_id and visibility flag.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest
from sqlalchemy.dialects import postgresql

from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database import row_mapping
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.conversation_call_store import ConversationCallStore
from tests.utils.postgresql_helpers import make_postgresql_db


def _observe_stream_wakes(monkeypatch: pytest.MonkeyPatch, notify: Callable[[str], Awaitable[None]]) -> None:
    """Report each conversation-stream wake to *notify*, at the public wake every single-conversation notify uses."""

    async def _wake(conversation_ids: Iterable[str], *, tenant_id: str | None = None) -> None:
        for conversation_id in conversation_ids:
            await notify(conversation_id)

    monkeypatch.setattr(
        "agentflow_core.database.conversation_stream_notifications.notify_conversation_streams_changed",
        _wake,
    )


pytestmark = pytest.mark.usefixtures("tenant_a_environment")


@pytest.fixture(autouse=True)
def _mock_owned_writer_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    # These sessions record SQL shape, not writer admission. Actual PG ownership
    # and parent timestamp behavior have their own integration flows.
    monkeypatch.setattr("agentflow_core.database.response_write_fences.fence_part_writer_in_session", AsyncMock())
    monkeypatch.setattr("agentflow_core.job_control.settlements.fence_execution_completion_in_session", AsyncMock())


class _FakePartRow:
    """Stand-in for the ConversationPart ORM object."""

    def __init__(self, *, part_id: str, conversation_id: str) -> None:
        self.id = part_id
        self.conversation_id = conversation_id
        self.part_type = "agent_reasoning"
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
        self.started_at = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)
        self.completed_at = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)
        self.duration_ms = 0
        self.replaced_at = None
        self.display_metadata = {}
        self.extra_metadata = {}
        self.feedback = None
        self.feedback_updated_at = None


class _TrackedAttachment:
    """Attachment stand-in that records when FK fields are mutated."""

    def __init__(
        self,
        captured: list[dict[str, Any]],
        *,
        attachment_id: str,
        conversation_id: str | None = None,
        part_id: str | None = None,
    ) -> None:
        self._captured = captured
        self.id = attachment_id
        self._conversation_id = conversation_id
        self._part_id = part_id

    @property
    def conversation_id(self) -> str | None:
        return self._conversation_id

    @conversation_id.setter
    def conversation_id(self, value: str | None) -> None:
        self._captured.append({"op": "set_conversation_id", "attachment_id": self.id, "value": value})
        self._conversation_id = value

    @property
    def part_id(self) -> str | None:
        return self._part_id

    @part_id.setter
    def part_id(self, value: str | None) -> None:
        self._captured.append({"op": "set_part_id", "attachment_id": self.id, "value": value})
        self._part_id = value


class _CapturingSession:
    """Record every execute() call so tests can verify the parent bump fires."""

    def __init__(
        self,
        captured: list[dict[str, Any]],
        part_row: _FakePartRow | dict[str, _FakePartRow] | None,
        attachments: list[_TrackedAttachment] | None = None,
    ) -> None:
        self._captured = captured
        self._part_rows = part_row if isinstance(part_row, dict) else ({part_row.id: part_row} if part_row else {})
        self._attachments = attachments or []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        # Recorded so tests can assert that post-commit work (the conversation
        # stream wake) runs after the pooled connection is released.
        self._captured.append({"op": "session_exit"})
        return False

    def add(self, obj):
        # Parts are created via ORM; stash for inspection if needed.
        self._captured.append({"op": "add", "obj": obj})

    async def execute(self, stmt, params=None):
        self._captured.append({"op": "execute", "stmt": stmt, "params": params})
        sql = str(stmt)
        if "SELECT conversation_parts.id" in sql and "FROM conversation_parts" in sql:
            lookup_id = next(iter(stmt.compile().params.values()), None)
            return SimpleNamespace(scalar_one_or_none=lambda: self._part_rows.get(lookup_id))
        if "SELECT conversation_parts.conversation_id" in sql and "FROM conversation_parts" in sql:
            lookup_id = next(iter(stmt.compile().params.values()), None)
            row = self._part_rows.get(lookup_id)
            conversation_id = row.conversation_id if row is not None else None
            return SimpleNamespace(scalar_one_or_none=lambda: conversation_id)

        if "FROM attachments" in sql:
            attachments = self._attachments

            class _AttachmentScalars:
                def all(__self):
                    return attachments

            return SimpleNamespace(scalars=lambda: _AttachmentScalars())

        first_row = None
        if "RETURNING next_conversation_part_seq - :block_size AS start_seq" in sql:
            first_row = SimpleNamespace(start_seq=2)
        elif "RETURNING next_conversation_part_seq - 1 AS seq" in sql:
            first_row = SimpleNamespace(seq=2)

        class _Result:
            def first(_self):
                return first_row

            def scalar_one_or_none(_self):
                return None

            def scalars(_self):
                class _Scalars:
                    def all(__self):
                        return []

                return _Scalars()

        return _Result()

    async def get(self, model, key, **_kwargs):
        return self._part_rows.get(key)

    async def flush(self):
        self._captured.append({"op": "flush"})

    async def commit(self):
        self._captured.append({"op": "commit"})

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        """``AsyncSession.begin()``: commit on a clean exit; a raise skips the commit (rollback)."""
        yield
        await self.commit()


class _SessionFactory:
    def __init__(
        self,
        captured: list[dict[str, Any]],
        part_row: _FakePartRow | dict[str, _FakePartRow] | None,
        attachments: list[_TrackedAttachment] | None = None,
    ) -> None:
        self._captured = captured
        self._part_row = part_row
        self._attachments = attachments

    def __call__(self):
        return _CapturingSession(self._captured, self._part_row, self._attachments)


def test_conversation_part_data_rejects_non_integer_seq():
    with pytest.raises(ValidationError):
        ConversationPartData(
            id="part_bad_seq",
            conversation_id="conv_1",
            part_type="user",
            seq=True,
            content="hi",
        )


class _SubAgentHistorySession:
    def __init__(self) -> None:
        self.execute_calls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params=None):
        self.execute_calls.append(str(stmt))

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


def _append_seq_executes(captured: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bumps: list[dict[str, Any]] = []
    for entry in captured:
        if entry.get("op") != "execute":
            continue
        sql = str(entry["stmt"])
        if "UPDATE conversations" in sql and "append_seq = append_seq + 1" in sql:
            bumps.append(entry)
    return bumps


def _structural_version_executes(captured: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bumps: list[dict[str, Any]] = []
    for entry in captured:
        if entry.get("op") != "execute":
            continue
        sql = str(entry["stmt"])
        if "UPDATE conversations" in sql and "structural_version = structural_version + 1" in sql:
            bumps.append(entry)
    return bumps


def _seq_reservation_executes(captured: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reservations: list[dict[str, Any]] = []
    for entry in captured:
        if entry.get("op") != "execute":
            continue
        sql = str(entry["stmt"])
        if "UPDATE conversations" in sql and "next_conversation_part_seq" in sql:
            reservations.append(entry)
    return reservations


async def test_create_conversation_part_bumps_parent_updated_at(monkeypatch: pytest.MonkeyPatch):
    captured: list[dict[str, Any]] = []
    notifications: list[tuple[str, bool]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    async def _notify(conversation_id: str) -> None:
        notifications.append((conversation_id, any(entry.get("op") == "commit" for entry in captured)))

    _observe_stream_wakes(monkeypatch, _notify)

    part = ConversationPartData(
        id="part_1",
        conversation_id="conv_target",
        part_type="tool_request",
        seq=1,
        content="hello",
        status="completed",
    )
    await ConversationPartStore(db).create_conversation_part(part)

    bumps = _bump_executes(captured)
    assert len(bumps) == 1, f"Expected exactly one parent bump, captured: {captured}"
    bump = bumps[0]
    assert bump["params"]["conversation_id"] == "conv_target"
    assert isinstance(bump["params"]["now"], datetime)
    # Tool requests are not user-visible — ``last_message_at`` must stay put.
    assert bump["params"]["is_visible"] is False
    sql = str(bump["stmt"])
    assert "CASE" in sql and ":is_visible" in sql and "last_message_at" in sql
    # GREATEST + COALESCE clamps both timestamps monotonically so concurrent
    # commits whose Python-captured ``now`` values arrive out of order
    # cannot drag the columns backwards.
    assert "GREATEST(COALESCE(last_message_at" in sql
    assert "GREATEST(COALESCE(updated_at" in sql
    assert len(_replay_version_executes(captured)) == 1
    assert len(_append_seq_executes(captured)) == 1
    assert _structural_version_executes(captured) == []
    # Bump must commit alongside the part insert.
    assert any(e.get("op") == "commit" for e in captured)
    assert notifications == [("conv_target", True)]


async def test_create_user_message_part_bumps_last_message_at():
    """User-message parts must bump ``last_message_at`` so the unread blue-dot fires."""
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    part = ConversationPartData(
        id="up_user_1",
        conversation_id="conv_user_msg",
        part_type="user",
        seq=1,
        content="hi there",
        started_at=datetime(2026, 5, 14, 9, 0, tzinfo=timezone.utc),
    )
    await ConversationPartStore(db).create_conversation_part(part)

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    assert bumps[0]["params"]["is_visible"] is True
    assert bumps[0]["params"]["conversation_id"] == "conv_user_msg"


async def test_create_history_compaction_part_bumps_structural_version():
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    part = ConversationPartData(
        id="ctx_compaction_conv_1_10",
        conversation_id="conv_compacted",
        part_type="system_event",
        seq=10,
        content="<system_events><history_compacted/></system_events>",
        extra_metadata={"trigger_type": "history_compaction"},
    )

    await ConversationPartStore(db).create_conversation_part(part)

    assert len(_append_seq_executes(captured)) == 1
    assert len(_structural_version_executes(captured)) == 1


async def test_create_conversation_part_with_attachments_flushes_part_before_linking():
    captured: list[dict[str, Any]] = []
    attachment = _TrackedAttachment(captured, attachment_id="file_1")
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None, attachments=[attachment])

    part = ConversationPartData(
        id="up_user_with_attachment",
        conversation_id="conv_user_attachment",
        part_type="user",
        seq=1,
        content="image attached",
        started_at=datetime(2026, 6, 9, 13, 30, tzinfo=timezone.utc),
    )

    await ConversationPartStore(db).create_conversation_part_with_attachments(part, ["file_1"])

    ops = [entry["op"] for entry in captured]
    assert ops.index("add") < ops.index("flush")
    assert ops.index("flush") < ops.index("set_part_id")
    assert ops.index("set_part_id") < ops.index("commit")
    assert attachment.conversation_id == "conv_user_attachment"
    assert attachment.part_id == "up_user_with_attachment"


async def test_create_agent_text_part_bumps_last_message_at():
    """Top-level ``agent_text`` parts are the assistant's visible reply — bump."""
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    part = ConversationPartData(
        id="seg_agent_1",
        conversation_id="conv_agent_text",
        part_type="agent_text",
        seq=2,
        content="here is the answer",
        call_id="call_x",
        root_call_id="call_x",
    )
    await ConversationPartStore(db).create_conversation_part(part)

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    assert bumps[0]["params"]["is_visible"] is True


async def test_create_agent_reasoning_part_does_not_bump_last_message_at():
    """Reasoning/thinking parts are not user-visible content."""
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    part = ConversationPartData(
        id="seg_reason_1",
        conversation_id="conv_reason",
        part_type="agent_reasoning",
        seq=2,
        content="thinking about it...",
    )
    await ConversationPartStore(db).create_conversation_part(part)

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    assert bumps[0]["params"]["is_visible"] is False


async def test_create_system_event_part_does_not_bump_last_message_at():
    """System events bump ``updated_at`` (background activity) but not the unread comparator."""
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    part = ConversationPartData(
        id="sys_evt_1",
        conversation_id="conv_sys",
        part_type="system_event",
        seq=3,
        content="<event>artifact refreshed</event>",
    )
    await ConversationPartStore(db).create_conversation_part(part)

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    assert bumps[0]["params"]["is_visible"] is False


async def test_create_agent_text_in_sub_agent_scope_does_not_bump_last_message_at():
    """Agent-text inside a sub-agent scope (parent_call_id != None) is not top-level."""
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    part = ConversationPartData(
        id="seg_sub_1",
        conversation_id="conv_sub",
        part_type="agent_text",
        seq=5,
        content="sub-agent's internal reply",
        parent_call_id="parent_call_xyz",
        root_call_id="root_call_xyz",
    )
    await ConversationPartStore(db).create_conversation_part(part)

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    assert bumps[0]["params"]["is_visible"] is False


async def test_create_hidden_user_part_does_not_bump_last_message_at():
    """Injected / ui_hidden parts (e.g. parent-agent message injection) are not user-facing."""
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    part = ConversationPartData(
        id="inject_1",
        conversation_id="conv_inject",
        part_type="user",
        seq=6,
        content="parent-agent injected query",
        extra_metadata={"injected": True, "source": "parent_agent"},
    )
    await ConversationPartStore(db).create_conversation_part(part)

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    assert bumps[0]["params"]["is_visible"] is False


async def test_complete_execution_part_atomic_bumps_parent_updated_at():
    captured: list[dict[str, Any]] = []
    request_row = _FakePartRow(part_id="call_1", conversation_id="conv_atomic")
    request_row.part_type = "tool_request"
    request_row.status = "running"
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=request_row)

    await ConversationPartStore(db).complete_execution_part_atomic(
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
    assert response_row.seq == 2
    assert response_row.call_id == request_row.call_id
    assert response_row.parent_call_id == request_row.parent_call_id
    assert response_row.root_call_id == request_row.root_call_id
    assert response_row.tool_name == request_row.tool_name

    bumps = _bump_executes(captured)
    assert len(bumps) == 1, f"Expected exactly one parent bump, captured: {captured}"
    bump = bumps[0]
    assert bump["params"]["conversation_id"] == "conv_atomic"
    assert isinstance(bump["params"]["now"], datetime)
    assert "GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now)" in str(bump["stmt"])
    # Tool-completion path must not touch ``last_message_at`` — the column
    # only moves on user-visible parts (the conditional CASE expression is
    # specific to ``create_conversation_part`` + ``update_conversation_part``).
    assert "last_message_at" not in str(bump["stmt"])
    reservations = _seq_reservation_executes(captured)
    assert len(_replay_version_executes(captured)) == 1
    assert len(reservations) == 1
    reservation_sql = str(reservations[0]["stmt"])
    assert "SELECT COALESCE(MAX(seq), -1) + 1" in reservation_sql
    assert "GREATEST(" in reservation_sql


async def test_complete_execution_part_atomic_copies_replaced_at_to_new_response():
    captured: list[dict[str, Any]] = []
    request_row = _FakePartRow(part_id="call_replaced", conversation_id="conv_atomic")
    request_row.part_type = "tool_request"
    request_row.status = "running"
    request_row.replaced_at = datetime(2026, 4, 26, 12, 30, tzinfo=timezone.utc)
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=request_row)

    await ConversationPartStore(db).complete_execution_part_atomic(
        request_part_id="call_replaced",
        response_part_id="call_replaced__response",
        request_updates={"status": "completed"},
        response_updates={"status": "completed", "seq": 44},
    )

    added_rows = [entry["obj"] for entry in captured if entry.get("op") == "add"]
    assert len(added_rows) == 1
    response_row = added_rows[0]
    assert response_row.id == "call_replaced__response"
    assert response_row.seq == 44
    assert response_row.replaced_at == request_row.replaced_at
    assert len(_seq_reservation_executes(captured)) == 0


async def test_complete_execution_part_atomic_preserves_existing_response_seq_on_retry():
    captured: list[dict[str, Any]] = []
    request_row = _FakePartRow(part_id="call_retry", conversation_id="conv_atomic")
    request_row.part_type = "tool_request"
    request_row.status = "running"
    response_row = _FakePartRow(part_id="call_retry__response", conversation_id="conv_atomic")
    response_row.part_type = "tool_response"
    response_row.seq = 9
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(
        captured,
        {
            request_row.id: request_row,
            response_row.id: response_row,
        },
    )

    await ConversationPartStore(db).complete_execution_part_atomic(
        request_part_id=request_row.id,
        response_part_id=response_row.id,
        request_updates={"status": "completed"},
        response_updates={"status": "completed"},
    )

    assert response_row.seq == 9
    assert len(_seq_reservation_executes(captured)) == 0
    assert not [entry for entry in captured if entry.get("op") == "add"]
    # Retrying a streamed completion only changes lifecycle fields; the
    # canonical response content and ordering are unchanged, so the snapshot
    # remains structurally valid.
    assert _structural_version_executes(captured) == []


@pytest.mark.parametrize(
    ("field", "before", "after"),
    [
        ("output_data", {"partial": True}, {"final": True}),
        ("extra_metadata", {"cached_tool_result": False}, {"cached_tool_result": True}),
    ],
)
async def test_complete_execution_part_atomic_bumps_structure_for_changed_replay_data(field, before, after):
    captured: list[dict[str, Any]] = []
    request_row = _FakePartRow(part_id="call_content_change", conversation_id="conv_atomic")
    request_row.part_type = "tool_request"
    request_row.status = "running"
    response_row = _FakePartRow(part_id="call_content_change__response", conversation_id="conv_atomic")
    response_row.part_type = "tool_response"
    setattr(response_row, field, before)
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(
        captured,
        {
            request_row.id: request_row,
            response_row.id: response_row,
        },
    )

    await ConversationPartStore(db).complete_execution_part_atomic(
        request_part_id=request_row.id,
        response_part_id=response_row.id,
        request_updates={"status": "completed"},
        response_updates={"status": "completed", field: after},
    )

    assert getattr(response_row, field) == after
    assert len(_structural_version_executes(captured)) == 1


async def test_complete_execution_part_atomic_does_not_rewrite_after_terminal_request():
    captured: list[dict[str, Any]] = []
    request_row = _FakePartRow(part_id="call_terminal", conversation_id="conv_atomic")
    request_row.part_type = "tool_request"
    request_row.status = "cancelled"
    response_row = _FakePartRow(part_id="call_terminal__response", conversation_id="conv_atomic")
    response_row.part_type = "tool_response"
    response_row.status = "cancelled"
    response_row.output_data = {"original": True}
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(
        captured,
        {
            request_row.id: request_row,
            response_row.id: response_row,
        },
    )

    result = await ConversationPartStore(db).complete_execution_part_atomic(
        request_part_id=request_row.id,
        response_part_id=response_row.id,
        request_updates={"status": "completed"},
        response_updates={"status": "completed", "output_data": {"revived": True}},
    )

    assert result is not None
    assert result.output_data == {"original": True}
    assert request_row.status == "cancelled"
    assert response_row.status == "cancelled"
    assert response_row.output_data == {"original": True}
    # Only the two lookups reach the DB — the session's exit marker is
    # bookkeeping for the notification-ordering tests, not a statement.
    statements = [entry for entry in captured if entry["op"] == "execute"]
    assert len(statements) == 2
    assert "SELECT conversation_parts.id" in str(statements[0]["stmt"])
    assert request_row.id in statements[0]["stmt"].compile().params.values()
    assert "FOR UPDATE" in str(statements[1]["stmt"])
    assert not [entry for entry in captured if entry.get("op") in {"add", "flush", "commit"}]
    assert len(_bump_executes(captured)) == 0
    assert len(_seq_reservation_executes(captured)) == 0


async def test_complete_execution_part_atomic_rejects_bad_response_seq_on_retry():
    captured: list[dict[str, Any]] = []
    request_row = _FakePartRow(part_id="call_bad_seq", conversation_id="conv_atomic")
    request_row.part_type = "tool_request"
    request_row.status = "running"
    response_row = _FakePartRow(part_id="call_bad_seq__response", conversation_id="conv_atomic")
    response_row.part_type = "tool_response"
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(
        captured,
        {
            request_row.id: request_row,
            response_row.id: response_row,
        },
    )

    with pytest.raises(ValueError, match="seq must be an int"):
        await ConversationPartStore(db).complete_execution_part_atomic(
            request_part_id=request_row.id,
            response_part_id=response_row.id,
            request_updates={"status": "completed"},
            response_updates={"status": "completed", "seq": None},
        )


async def test_complete_execution_part_atomic_rejects_string_completed_at():
    captured: list[dict[str, Any]] = []
    request_row = _FakePartRow(part_id="call_bad_timestamp", conversation_id="conv_atomic")
    request_row.part_type = "tool_request"
    request_row.status = "running"
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=request_row)

    with pytest.raises(ValueError, match="completed_at must be a datetime"):
        await ConversationPartStore(db).complete_execution_part_atomic(
            request_part_id=request_row.id,
            response_part_id="call_bad_timestamp__response",
            request_updates={"status": "completed", "completed_at": "2026-04-26T12:30:00"},
            response_updates={"status": "completed"},
        )


async def test_reserve_conversation_part_seq_block_rejects_non_integer_block_size():
    db = make_postgresql_db()

    with pytest.raises(ValueError, match="block_size must be an integer"):
        await ConversationPartStore(db).reserve_conversation_part_seq_block("conv_atomic", block_size=True)


async def test_update_conversation_part_can_bump_parent_updated_at():
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_1", conversation_id="conv_update")
    # _FakePartRow defaults part_type to ``agent_reasoning`` — neither user nor
    # ``agent_text``, so visibility must resolve False.
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "part_1",
        {"content": "new checkpoint", "status": "completed"},
        bump_conversation_activity=True,
    )

    bumps = _bump_executes(captured)
    assert len(bumps) == 1, f"Expected exactly one parent bump, captured: {captured}"
    bump = bumps[0]
    assert bump["params"]["conversation_id"] == "conv_update"
    assert isinstance(bump["params"]["now"], datetime)
    assert bump["params"]["is_visible"] is False
    sql = str(bump["stmt"])
    assert "CASE" in sql and ":is_visible" in sql and "last_message_at" in sql
    # GREATEST + COALESCE clamps both timestamps monotonically so concurrent
    # commits whose Python-captured ``now`` values arrive out of order
    # cannot drag the columns backwards.
    assert "GREATEST(COALESCE(last_message_at" in sql
    assert "GREATEST(COALESCE(updated_at" in sql
    assert len(_replay_version_executes(captured)) == 1


async def test_update_conversation_part_rejects_unknown_update_key():
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_1", conversation_id="conv_update")
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    with pytest.raises(ValueError, match="Unknown conversation part update field 'statuz'"):
        await ConversationPartStore(db).update_conversation_part("part_1", {"statuz": "completed"})


def test_apply_updates_rejects_unknown_update_key():
    row = SimpleNamespace(extra_metadata={})

    row_mapping.apply_updates(row, {"metadata": {"ok": True}})
    assert row.extra_metadata == {"ok": True}

    with pytest.raises(ValueError, match="Unknown update field 'metdata'"):
        row_mapping.apply_updates(row, {"metdata": {"typo": True}})


def test_apply_updates_can_clear_allowlisted_none_keys_while_skipping_other_none_values():
    row = SimpleNamespace(system_prompt="legacy prompt", custom_instructions="keep me")

    row_mapping.apply_updates(
        row,
        {"system_prompt": None, "custom_instructions": None},
        skip_none=True,
        allow_none_keys={"system_prompt"},
    )

    assert row.system_prompt is None
    assert row.custom_instructions == "keep me"


async def test_update_conversation_part_visible_part_bumps_last_message_at():
    """Updating a top-level ``agent_text`` part (e.g. streaming-finalize checkpoint)
    must bump ``last_message_at`` — the assistant's final reply is the visible
    surface for the unread comparator.
    """
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="seg_visible", conversation_id="conv_update_visible")
    part_row.part_type = "agent_text"
    part_row.parent_call_id = None
    part_row.extra_metadata = {}
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "seg_visible",
        {"content": "final reply", "status": "completed"},
        bump_conversation_activity=True,
    )

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    assert bumps[0]["params"]["is_visible"] is True


async def test_update_tool_request_part_does_not_bump_last_message_at():
    """Updating a tool-request row (progress output) bumps ``updated_at`` but not the unread comparator."""
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="call_tool", conversation_id="conv_update_tool")
    part_row.part_type = "tool_request"
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "call_tool",
        {"output_data": {"progress": 0.5}},
        bump_conversation_activity=True,
    )

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    assert bumps[0]["params"]["is_visible"] is False


async def test_update_conversation_part_without_touch_still_bumps_replay_version():
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_1", conversation_id="conv_update")
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "part_1",
        {"content": "stream checkpoint", "status": "streaming"},
        bump_conversation_activity=False,
    )

    assert _bump_executes(captured) == []
    replay_bumps = _replay_version_executes(captured)
    assert len(replay_bumps) == 1
    assert replay_bumps[0]["params"]["conversation_id"] == "conv_update"
    assert _append_seq_executes(captured) == []
    assert len(_structural_version_executes(captured)) == 1


async def test_update_conversation_part_can_skip_replay_version_bump_for_stream_checkpoint():
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_stream", conversation_id="conv_stream")
    part_row.part_type = "agent_text"
    part_row.parent_call_id = None
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "part_stream",
        {
            "content": "partial",
            "status": "streaming",
            "extra_metadata": {"stream_state": "streaming", "partial": True},
        },
        bump_conversation_activity=True,
        bump_replay_version=False,
    )

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    assert bumps[0]["params"]["conversation_id"] == "conv_stream"
    assert "replay_version = replay_version + 1" not in str(bumps[0]["stmt"])
    assert _replay_version_executes(captured) == []
    assert _append_seq_executes(captured) == []
    # ``bump_replay_version=False`` suppresses notification bookkeeping only;
    # it cannot hide a canonical content change from snapshot readers.
    assert len(_structural_version_executes(captured)) == 1


async def test_terminal_stream_checkpoint_keeps_structural_version_when_content_is_unchanged():
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_terminal", conversation_id="conv_terminal")
    part_row.part_type = "agent_text"
    part_row.content = "final reply"
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "part_terminal",
        {
            "content": "final reply",
            "status": "completed",
            "extra_metadata": {"stream_state": "completed", "partial": False},
        },
        bump_conversation_activity=True,
        bump_structural_version=False,
    )

    assert len(_replay_version_executes(captured)) == 1
    assert _structural_version_executes(captured) == []


async def test_unknown_extra_metadata_key_bumps_structural_version():
    """An unrecognised metadata key must be assumed replay-visible.

    Whether a key reaches the model is a property of the key, and the writer of
    a new one has no reason to visit this module. Classifying only the known
    operational keys as invisible means the unknown case costs a rebuild
    instead of serving a snapshot the model has already outgrown.
    """
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_unknown_meta", conversation_id="conv_unknown_meta")
    part_row.part_type = "agent_text"
    part_row.content = "final reply"
    part_row.extra_metadata = {"stream_state": "completed"}
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "part_unknown_meta",
        {
            "content": "final reply",
            "extra_metadata": {"stream_state": "completed", "a_new_replayed_sidecar": {"text": "hi"}},
        },
        bump_conversation_activity=True,
        bump_structural_version=False,
    )

    assert len(_structural_version_executes(captured)) == 1


async def test_operational_extra_metadata_keys_keep_the_structural_snapshot():
    """The known bookkeeping keys stay invisible so streaming stays cheap."""
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_ops_meta", conversation_id="conv_ops_meta")
    part_row.part_type = "agent_text"
    part_row.content = "final reply"
    part_row.extra_metadata = {"stream_state": "streaming", "partial": True}
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "part_ops_meta",
        {
            "content": "final reply",
            "extra_metadata": {
                "stream_state": "completed",
                "partial": False,
                "is_error": False,
                "final_response": True,
                "terminal_outcome": "completed",
                "tool_timing_ms": {"total_before_persistence": 12},
            },
        },
        bump_conversation_activity=True,
        bump_structural_version=False,
    )

    assert _structural_version_executes(captured) == []


async def test_terminal_stream_checkpoint_replacement_still_bumps_structural_version():
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_terminal_replace", conversation_id="conv_terminal_replace")
    part_row.part_type = "agent_text"
    part_row.content = "draft reply"
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "part_terminal_replace",
        {"content": "final reply", "status": "completed"},
        bump_conversation_activity=True,
        bump_structural_version=False,
    )

    assert len(_replay_version_executes(captured)) == 1
    assert len(_structural_version_executes(captured)) == 1


async def test_stream_checkpoint_then_worker_restart_completion_does_not_rebump_structure():
    """A restart can replay the terminal checkpoint after a durable partial."""
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="part_restart", conversation_id="conv_restart")
    part_row.part_type = "agent_text"
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "part_restart",
        {"content": "partial", "status": "streaming"},
        bump_conversation_activity=True,
        bump_replay_version=False,
        bump_structural_version=False,
    )
    await ConversationPartStore(db).update_conversation_part(
        "part_restart",
        {"content": "partial", "status": "completed"},
        bump_conversation_activity=True,
        bump_structural_version=False,
    )

    # The partial content changed canonical history once. The replayed
    # terminal status is lifecycle-only and must not discard the snapshot again.
    assert len(_structural_version_executes(captured)) == 1


async def test_get_sub_agent_history_filters_children_by_conversation_id():
    session = _SubAgentHistorySession()
    db = make_postgresql_db()
    db._async_session_factory = _SubAgentHistorySessionFactory(session)

    await ConversationCallStore(db).get_sub_agent_history_parts("conv_target", "RecordsAgent", before_seq=10)

    assert len(session.execute_calls) == 1
    child_query = session.execute_calls[0]
    assert "conversation_parts.conversation_id" in child_query
    assert "conversation_parts.parent_call_id IN" in child_query
    assert "IN (SELECT conversation_parts.call_id" in child_query


async def test_create_conversation_part_uses_greatest_monotonic_clamp():
    """The bump UPDATE must wrap both timestamps in
    ``GREATEST(COALESCE(..., epoch), :now)``. Two visible-part inserts
    that capture ``now`` in opposite commit order would otherwise let the
    later commit (with the earlier Python-captured ``now``) drag
    ``last_message_at`` backwards — the SPA would then briefly miss the
    later message and re-fire the unread dot once the column corrects.

    Compiling the captured ``text()`` statement through the PostgreSQL
    dialect proves the bind parameters render — ``:now`` / ``:is_visible``
    / ``:conversation_id`` resolve to driver placeholders — and surfaces
    the same SQL the server actually receives. A real-PG roundtrip would
    catch in-string typos like ``GREATTEST``; that lives in the
    ``tests/integration`` PG harness (skipped without ``DATABASE_URL``).
    """
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    part = ConversationPartData(
        id="part_visible",
        conversation_id="conv_concurrent",
        part_type="user",
        seq=1,
        content="hi",
    )
    await ConversationPartStore(db).create_conversation_part(part)

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    stmt = bumps[0]["stmt"]
    sql = str(stmt)
    assert "updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now)" in sql
    assert "GREATEST(COALESCE(last_message_at, 'epoch'::timestamptz), :now)" in sql

    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), %(now)s)" in compiled
    assert "GREATEST(COALESCE(last_message_at, 'epoch'::timestamptz), %(now)s)" in compiled
    assert "WHEN %(is_visible)s" in compiled
    assert "WHERE id = %(conversation_id)s" in compiled


async def test_update_conversation_part_hide_post_bump_does_not_rollback_last_message_at():
    """Moderation case: a part that WAS visible got its ``ui_hidden`` flag
    set to True. ``update_conversation_part`` reads ``is_visible`` from
    POST-setattr state — so this write sees ``is_visible=False`` and does
    NOT touch ``last_message_at``. The earlier bump that landed when the
    part was first visible therefore survives — ``last_message_at``
    answers "was there ever visible activity?" and rolling it back would
    also race with concurrent visible writes.
    """
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="seg_moderated", conversation_id="conv_moderate")
    part_row.part_type = "agent_text"
    part_row.parent_call_id = None
    # Pre-state: visible (no suppression flags).
    part_row.extra_metadata = {}
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    # Moderation flips ui_hidden=True after the original visible bump
    # already landed. ``setattr`` mutates the ORM row, and the
    # post-setattr visibility check resolves False.
    await ConversationPartStore(db).update_conversation_part(
        "seg_moderated",
        {"extra_metadata": {"ui_hidden": True}},
        bump_conversation_activity=True,
    )

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    bump = bumps[0]
    # Post-setattr visibility = False → the CASE branch skips
    # ``last_message_at`` entirely. The column keeps the earlier bump.
    assert bump["params"]["is_visible"] is False
    sql = str(bump["stmt"])
    assert "ELSE last_message_at" in sql


@pytest.mark.parametrize(
    "unhide_update",
    [
        # Producer flips the flag to a falsy form — still recognized as un-hidden.
        pytest.param({"extra_metadata": {"ui_hidden": "false"}}, id="ui_hidden_false_string"),
        # Producer strips the flag entirely.
        pytest.param({"extra_metadata": {}}, id="extra_metadata_emptied"),
    ],
)
async def test_update_conversation_part_unhide_post_bump_bumps_last_message_at(
    unhide_update: dict[str, Any],
) -> None:
    """Inverse of the moderation case: a previously-hidden agent_text gets
    un-hidden (``ui_hidden`` flipped to a falsy form or removed). The
    post-setattr visibility check now resolves True, so the bump UPDATE's
    CASE branch enters ``GREATEST(COALESCE(last_message_at, 'epoch'::timestamptz), :now)``
    and the column advances. This locks the symmetric behavior of the
    hide path: ``last_message_at`` follows post-setattr visibility, not
    pre-setattr.
    """
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="seg_unhidden", conversation_id="conv_unhide")
    part_row.part_type = "agent_text"
    part_row.parent_call_id = None
    # Pre-state: hidden via the canonical Python-bool form.
    part_row.extra_metadata = {"ui_hidden": True}
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    await ConversationPartStore(db).update_conversation_part(
        "seg_unhidden",
        unhide_update,
        bump_conversation_activity=True,
    )

    bumps = _bump_executes(captured)
    assert len(bumps) == 1
    bump = bumps[0]
    # Post-setattr extra_metadata no longer marks the part hidden, so the
    # visibility predicate clears and the GREATEST clamp branch fires.
    assert bump["params"]["is_visible"] is True
    sql = str(bump["stmt"])
    assert "GREATEST(COALESCE(last_message_at, 'epoch'::timestamptz), :now)" in sql


async def test_update_conversation_part_rejects_none_extra_metadata():
    captured: list[dict[str, Any]] = []
    part_row = _FakePartRow(part_id="seg_none_meta", conversation_id="conv_none_meta")
    part_row.part_type = "agent_text"
    part_row.parent_call_id = None
    part_row.extra_metadata = {}
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=part_row)

    with pytest.raises(ValueError, match="extra_metadata must be a JSON object"):
        await ConversationPartStore(db).update_conversation_part(
            "seg_none_meta",
            {"extra_metadata": None},
            bump_conversation_activity=True,
        )


async def test_part_write_wakes_streams_after_releasing_the_db_session(monkeypatch: pytest.MonkeyPatch):
    """The Redis wake must not run while the pooled DB connection is held.

    ``notify_conversation_stream_changed`` talks to Redis, and a streamed
    response issues it roughly 25 times. Firing it inside the session context
    pinned one of the few pooled connections across that Redis I/O for every
    one. It still has to follow the commit — a woken subscriber immediately
    re-reads the conversation — so the order is commit, session exit, notify.
    """
    captured: list[dict[str, Any]] = []
    order: list[str] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    async def _notify(conversation_id: str) -> None:
        order.append(f"notify:{conversation_id}")
        captured.append({"op": "notify"})

    _observe_stream_wakes(monkeypatch, _notify)

    part = ConversationPartData(
        id="part_order_1",
        conversation_id="conv_order",
        part_type="tool_request",
        seq=1,
        content="hello",
        status="completed",
    )
    created = await ConversationPartStore(db).create_conversation_part(part)

    assert created.id == "part_order_1"
    assert order == ["notify:conv_order"]
    ops = [entry["op"] for entry in captured if entry["op"] in {"commit", "session_exit", "notify"}]
    assert ops == ["commit", "session_exit", "notify"]


async def test_part_update_wakes_streams_after_releasing_the_db_session(monkeypatch: pytest.MonkeyPatch):
    """Same ordering contract on the update path."""
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    row = _FakePartRow(part_id="part_update_1", conversation_id="conv_update")
    db._async_session_factory = _SessionFactory(captured, part_row=row)

    async def _notify(conversation_id: str) -> None:
        captured.append({"op": "notify", "conversation_id": conversation_id})

    _observe_stream_wakes(monkeypatch, _notify)

    await ConversationPartStore(db).update_conversation_part("part_update_1", {"status": "completed"})

    ops = [entry["op"] for entry in captured if entry["op"] in {"commit", "session_exit", "notify"}]
    assert ops == ["commit", "session_exit", "notify"]
    assert [e["conversation_id"] for e in captured if e["op"] == "notify"] == ["conv_update"]


async def test_execution_completion_wakes_streams_after_releasing_the_db_session(
    monkeypatch: pytest.MonkeyPatch,
):
    """Same ordering contract on the atomic execution-completion path.

    Every tool call and sub-agent call completes through here, so this was the
    highest-frequency remaining site holding a pooled connection across the
    Redis wake.
    """
    captured: list[dict[str, Any]] = []
    request_row = _FakePartRow(part_id="call_wake", conversation_id="conv_complete")
    request_row.part_type = "tool_request"
    request_row.status = "running"
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=request_row)

    async def _notify(conversation_id: str) -> None:
        captured.append({"op": "notify", "conversation_id": conversation_id})

    _observe_stream_wakes(monkeypatch, _notify)

    await ConversationPartStore(db).complete_execution_part_atomic(
        request_part_id="call_wake",
        response_part_id="call_wake__response",
        request_updates={"status": "completed"},
        response_updates={"status": "completed"},
    )

    ops = [entry["op"] for entry in captured if entry["op"] in {"commit", "session_exit", "notify"}]
    assert ops == ["commit", "session_exit", "notify"]
    assert [e["conversation_id"] for e in captured if e["op"] == "notify"] == ["conv_complete"]


async def test_execution_completion_does_not_wake_streams_when_nothing_was_updated(
    monkeypatch: pytest.MonkeyPatch,
):
    """A missing request row writes nothing, so it must not wake subscribers.

    The wake now lives outside the session, where it no longer sits behind the
    commit that used to gate it. Without the ``is not None`` guard a no-op
    completion would both publish a spurious generation bump and dereference
    ``None`` for the conversation id.
    """
    captured: list[dict[str, Any]] = []
    db = make_postgresql_db()
    db._async_session_factory = _SessionFactory(captured, part_row=None)

    async def _notify(conversation_id: str) -> None:
        captured.append({"op": "notify", "conversation_id": conversation_id})

    _observe_stream_wakes(monkeypatch, _notify)

    result = await ConversationPartStore(db).complete_execution_part_atomic(
        request_part_id="call_missing",
        response_part_id="call_missing__response",
        request_updates={"status": "completed"},
        response_updates={"status": "completed"},
    )

    assert result is None
    assert [entry["op"] for entry in captured if entry["op"] == "notify"] == []
