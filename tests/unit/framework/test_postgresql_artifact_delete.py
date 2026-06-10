"""Pin artifact type soft-delete cleanup SQL."""

from __future__ import annotations

import pytest

from framework.database import postgresql as postgresql_module
from tests.utils.postgresql_helpers import make_postgresql_db

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeDeleteRow:
    def __init__(self, *, deleted: bool, deactivated_assignments: int) -> None:
        self.deleted = deleted
        self.deactivated_assignments = deactivated_assignments


class _FakeExecuteResult:
    def __init__(self, *, deleted: bool | None, deactivated_assignments: int) -> None:
        self._deleted = deleted
        self._deactivated_assignments = deactivated_assignments

    def one_or_none(self) -> _FakeDeleteRow | None:
        if self._deleted is None:
            return None
        return _FakeDeleteRow(
            deleted=self._deleted,
            deactivated_assignments=self._deactivated_assignments,
        )


class _FakeSession:
    def __init__(self, *, deleted: bool | None, deactivated_assignments: int = 0) -> None:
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
async def test_delete_db_artifact_deactivates_agent_assignments_before_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession(deleted=True, deactivated_assignments=2)
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]
    log_calls: list[tuple[str, dict[str, object]]] = []

    def capture_info(message: str, **kwargs: object) -> None:
        log_calls.append((message, kwargs))

    monkeypatch.setattr(postgresql_module.logger, "info", capture_info)

    deleted = await db.delete_db_artifact("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

    assert deleted is True
    assert session.commit_count == 1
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
    assert log_calls == [
        (
            "Deleted artifact 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee' and deactivated 2 agent assignments",
            {
                "event": "artifact_deleted",
                "data": {
                    "artifact_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "deactivated_assignments": 2,
                },
            },
        )
    ]


@pytest.mark.asyncio
async def test_delete_db_artifact_returns_false_when_artifact_missing_or_inactive() -> None:
    session = _FakeSession(deleted=False)
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]

    deleted = await db.delete_db_artifact("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

    assert deleted is False
    assert session.commit_count == 1
    assert len(session.executed) == 1


@pytest.mark.asyncio
async def test_delete_db_artifact_returns_false_when_delete_query_returns_no_row() -> None:
    session = _FakeSession(deleted=None)
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]

    deleted = await db.delete_db_artifact("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

    assert deleted is False
    assert session.commit_count == 1
    assert "WITH deleted_artifact AS" in session.executed[0][0]
