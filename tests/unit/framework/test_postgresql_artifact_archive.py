"""Pin artifact type archival cleanup SQL."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from framework.database import _catalog_mixin as catalog_mixin_module, postgresql as postgresql_module
from tests.utils.postgresql_helpers import make_postgresql_db

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeExecuteResult:
    def __init__(self, *, archived: bool, row: dict | None = None) -> None:
        self._archived = archived
        self._row = row

    def first(self) -> dict | None:
        return self._row if self._row is not None else ({"id": "artifact-id"} if self._archived else None)

    def mappings(self) -> _FakeExecuteResult:
        return self


class _FakeSession:
    def __init__(
        self,
        *,
        archived: bool,
        row: dict | None = None,
    ) -> None:
        self._archived = archived
        self._row = row
        self.executed: list[tuple[str, dict[str, str] | None]] = []
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, statement, params=None):
        self.executed.append((str(statement), params))
        return _FakeExecuteResult(
            archived=self._archived,
            row=self._row,
        )

    async def commit(self) -> None:
        self.commit_count += 1


class _FakeSessionFactory:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def __call__(self) -> _FakeSession:
        return self._session


@pytest.mark.asyncio
async def test_archive_db_artifact_preserves_agent_assignments_for_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = AsyncMock()
    monkeypatch.setattr(catalog_mixin_module, "guard_owned_catalog_write", guard)
    session = _FakeSession(archived=True)
    db = make_postgresql_db()
    archived = await db._archive_db_artifact_in_session(
        session,  # type: ignore[arg-type]
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    )

    assert archived is True
    guard.assert_awaited_once_with(session, "artifact_type", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    assert session.commit_count == 0
    assert len(session.executed) == 1
    assert "UPDATE artifacts" in session.executed[0][0]
    assert "WHERE id = CAST(:id AS uuid)" in session.executed[0][0]
    assert "AND is_active = true" in session.executed[0][0]
    assert "agent_artifacts" not in session.executed[0][0]
    assert session.executed[0][1] == {"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}


@pytest.mark.asyncio
async def test_archive_db_artifact_returns_false_when_artifact_missing_or_inactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = AsyncMock()
    monkeypatch.setattr(catalog_mixin_module, "guard_owned_catalog_write", guard)
    session = _FakeSession(archived=False)
    db = make_postgresql_db()
    archived = await db._archive_db_artifact_in_session(
        session,  # type: ignore[arg-type]
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    )

    assert archived is False
    guard.assert_awaited_once_with(session, "artifact_type", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    assert session.commit_count == 0
    assert len(session.executed) == 1


@pytest.mark.asyncio
async def test_archive_db_artifact_resolves_review_markers_and_notifies_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(archived=True)
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]
    archive_row = AsyncMock(return_value=True)
    resolve_markers = AsyncMock(return_value=["conv_b", "conv_a", "conv_b"])
    notify = AsyncMock()
    monkeypatch.setattr(db, "_archive_db_artifact_in_session", archive_row)
    monkeypatch.setattr(db, "_resolve_artifact_review_markers_in_session", resolve_markers)
    monkeypatch.setattr(postgresql_module, "notify_conversation_stream_changed", notify)
    archived = await db.archive_db_artifact(
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "custom_artifact",
    )

    assert archived is True
    archive_row.assert_awaited_once_with(session, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    resolve_markers.assert_awaited_once_with(session, "custom_artifact")
    assert session.commit_count == 1
    assert [call.args for call in notify.await_args_list] == [("conv_a",), ("conv_b",)]


@pytest.mark.asyncio
async def test_archive_db_artifact_does_not_resolve_markers_when_archive_misses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(archived=False)
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]
    archive_row = AsyncMock(return_value=False)
    resolve_markers = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr(db, "_archive_db_artifact_in_session", archive_row)
    monkeypatch.setattr(db, "_resolve_artifact_review_markers_in_session", resolve_markers)
    monkeypatch.setattr(postgresql_module, "notify_conversation_stream_changed", notify)

    archived = await db.archive_db_artifact(
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "custom_artifact",
    )

    assert archived is False
    resolve_markers.assert_not_awaited()
    notify.assert_not_awaited()
    assert session.commit_count == 1


@pytest.mark.asyncio
async def test_restore_db_artifact_reactivates_definition_with_assignments_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = AsyncMock()
    monkeypatch.setattr(catalog_mixin_module, "guard_owned_catalog_write", guard)
    artifact_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    session = _FakeSession(archived=False, row={"id": artifact_id, "is_active": True})
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]

    restored = await db.restore_db_artifact(artifact_id)

    assert restored == {"id": artifact_id, "is_active": True}
    guard.assert_awaited_once_with(session, "artifact_type", artifact_id)
    sql, params = session.executed[0]
    assert "UPDATE artifacts SET is_active = true" in sql
    assert "AND is_active = false" in sql
    assert "agent_artifacts" not in sql
    assert params == {"id": artifact_id}
    assert session.commit_count == 1
