"""Artifact archival must notify each affected conversation after its transaction commits."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from tests.utils import catalog_writes
from tests.utils.catalog_writes import CatalogWrites
from tests.utils.postgresql_helpers import make_postgresql_db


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

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        """``AsyncSession.begin()``: commit on a clean exit; a raise skips the commit (rollback)."""
        yield
        await self.commit()


class _FakeSessionFactory:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def __call__(self) -> _FakeSession:
        return self._session


async def test_archive_db_artifact_resolves_review_markers_and_notifies_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(archived=True)
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]
    archive_row = AsyncMock(return_value=True)
    resolve_markers = AsyncMock(return_value=["conv_b", "conv_a", "conv_b"])
    notify = AsyncMock()

    class CatalogDouble(CatalogWrites):
        _archive_db_artifact_in_session = archive_row
        _resolve_artifact_review_markers_in_session = resolve_markers

    monkeypatch.setattr(catalog_writes, "notify_conversation_streams_changed", notify)
    archived = await CatalogDouble(db).archive_db_artifact(
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "custom_artifact",
    )

    assert archived is True
    archive_row.assert_awaited_once_with(session, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    resolve_markers.assert_awaited_once_with(session, "custom_artifact")
    assert session.commit_count == 1
    notify.assert_awaited_once()
    assert set(notify.await_args.args[0]) == {"conv_a", "conv_b"}


async def test_archive_db_artifact_does_not_resolve_markers_when_archive_misses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(archived=False)
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]
    archive_row = AsyncMock(return_value=False)
    resolve_markers = AsyncMock()
    notify = AsyncMock()

    class CatalogDouble(CatalogWrites):
        _archive_db_artifact_in_session = archive_row
        _resolve_artifact_review_markers_in_session = resolve_markers

    monkeypatch.setattr(catalog_writes, "notify_conversation_streams_changed", notify)

    archived = await CatalogDouble(db).archive_db_artifact(
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "custom_artifact",
    )

    assert archived is False
    resolve_markers.assert_not_awaited()
    notify.assert_awaited_once()
    assert list(notify.await_args.args[0]) == []
    assert session.commit_count == 1
