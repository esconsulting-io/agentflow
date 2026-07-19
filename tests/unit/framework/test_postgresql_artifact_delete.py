"""Pin artifact type soft-delete cleanup SQL."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from framework.database import postgresql as postgresql_module
from tests.utils.postgresql_helpers import make_postgresql_db

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeDeleteRow:
    def __init__(self, *, deleted: bool, deactivated_assignments: int) -> None:
        self.deleted = deleted
        self.deactivated_assignments = deactivated_assignments


class _FakeExecuteResult:
    def __init__(self, *, deleted: bool, deactivated_assignments: int) -> None:
        self._deleted = deleted
        self._deactivated_assignments = deactivated_assignments

    def one(self) -> _FakeDeleteRow:
        return _FakeDeleteRow(
            deleted=self._deleted,
            deactivated_assignments=self._deactivated_assignments,
        )


class _FakeSession:
    def __init__(self, *, deleted: bool, deactivated_assignments: int = 0) -> None:
        self._deleted = deleted
        self._deactivated_assignments = deactivated_assignments
        self.executed: list[tuple[str, dict[str, str] | None]] = []
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, statement, params=None):
        self.executed.append((str(statement), params))
        return _FakeExecuteResult(
            deleted=self._deleted,
            deactivated_assignments=self._deactivated_assignments,
        )

    async def commit(self) -> None:
        self.commit_count += 1


class _FakeSessionFactory:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def __call__(self) -> _FakeSession:
        return self._session


@pytest.mark.asyncio
async def test_delete_db_artifact_deactivates_agent_assignments() -> None:
    session = _FakeSession(deleted=True, deactivated_assignments=2)
    db = make_postgresql_db()
    deleted, deactivated_assignments = await db._delete_db_artifact_in_session(
        session,  # type: ignore[arg-type]
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    )

    assert deleted is True
    assert deactivated_assignments == 2
    assert session.commit_count == 0
    assert len(session.executed) == 1
    assert "WITH deleted_artifact AS" in session.executed[0][0]
    assert "UPDATE artifacts" in session.executed[0][0]
    assert "WHERE id = CAST(:id AS uuid)" in session.executed[0][0]
    assert "AND is_active = true" in session.executed[0][0]
    assert "deactivated_assignments AS" in session.executed[0][0]
    assert "UPDATE agent_artifacts" in session.executed[0][0]
    assert "WHERE artifact_id IN (SELECT id FROM deleted_artifact)" in session.executed[0][0]
    assert "EXISTS(SELECT 1 FROM deleted_artifact) AS deleted" in session.executed[0][0]
    assert "AS deactivated_assignments" in session.executed[0][0]
    assert session.executed[0][1] == {"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}


@pytest.mark.asyncio
async def test_delete_db_artifact_returns_false_when_artifact_missing_or_inactive() -> None:
    session = _FakeSession(deleted=False)
    db = make_postgresql_db()
    deleted, deactivated_assignments = await db._delete_db_artifact_in_session(
        session,  # type: ignore[arg-type]
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    )

    assert deleted is False
    assert deactivated_assignments == 0
    assert session.commit_count == 0
    assert len(session.executed) == 1


@pytest.mark.asyncio
async def test_delete_db_artifact_resolves_review_markers_in_the_delete_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(deleted=True, deactivated_assignments=2)
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]
    delete_row = AsyncMock(return_value=(True, 2))
    resolve_markers = AsyncMock(return_value=["conv_a"])
    monkeypatch.setattr(db, "_delete_db_artifact_in_session", delete_row)
    monkeypatch.setattr(db, "_resolve_artifact_review_markers_in_session", resolve_markers)
    notified: list[str] = []

    async def capture_notification(conversation_id: str) -> None:
        notified.append(conversation_id)

    monkeypatch.setattr(postgresql_module, "notify_conversation_stream_changed", capture_notification)
    monkeypatch.setattr(postgresql_module.logger, "info", lambda *_args, **_kwargs: None)

    deleted = await db.delete_db_artifact_with_review_resolution(
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "draft_email",
    )

    assert deleted is True
    delete_row.assert_awaited_once_with(session, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    resolve_markers.assert_awaited_once_with(session, "draft_email")
    assert session.commit_count == 1
    assert notified == ["conv_a"]
