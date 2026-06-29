"""Pin artifact review marker cleanup SQL."""

from __future__ import annotations

from typing import Any

import pytest

from framework.database import postgresql as postgresql_module
from tests.utils.postgresql_helpers import make_postgresql_db

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _RowsResult:
    def __init__(self, rows: list[tuple[str]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[str]]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, rows: list[tuple[str]]) -> None:
        self._rows = rows
        self.executed: list[tuple[str, dict[str, Any] | None]] = []
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, statement, params=None):
        self.executed.append((str(statement), params))
        return _RowsResult(self._rows)

    async def commit(self) -> None:
        self.commit_count += 1


class _FakeSessionFactory:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def __call__(self) -> _FakeSession:
        return self._session


@pytest.mark.asyncio
async def test_resolve_artifact_review_markers_filters_by_artifact_instance_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(rows=[("conv_b",), ("conv_a",), ("conv_b",)])
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]
    notified_conversation_ids: list[str] = []

    async def capture_notification(conversation_id: str) -> None:
        notified_conversation_ids.append(conversation_id)

    monkeypatch.setattr(postgresql_module, "notify_conversation_stream_changed", capture_notification)

    resolved_count = await db.resolve_artifact_review_markers("draft_email")

    assert resolved_count == 3
    assert session.commit_count == 1
    assert len(session.executed) == 1

    sql, params = session.executed[0]
    assert "UPDATE conversation_markers AS markers" in sql
    assert "markers.kind = 'needs_review'" in sql
    assert "markers.state = 'active'" in sql
    assert "markers.source_type = 'artifact'" in sql
    assert "markers.source_id IS NOT NULL" in sql
    assert "FROM artifact_instances AS artifacts" in sql
    assert "artifacts.id = markers.source_id" in sql
    assert "artifacts.artifact_type = :artifact_type" in sql
    assert "value->>" not in sql
    assert params is not None
    assert params["artifact_type"] == "draft_email"
    assert "now" in params
    assert notified_conversation_ids == ["conv_a", "conv_b"]
