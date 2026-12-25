"""Pin artifact review marker cleanup SQL."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.base import ArtifactReviewMarkerProjection, InternalArtifactPersistenceProjection
from tests.utils import catalog_writes
from tests.utils.catalog_writes import CatalogWrites
from tests.utils.postgresql_helpers import make_postgresql_db


class _RowsResult:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any | None:
        return self._rows[0][0] if self._rows else None


class _FakeSession:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows
        self.executed: list[tuple[str, dict[str, Any] | None]] = []

    async def execute(self, statement, params=None):
        self.executed.append((str(statement), params))
        return _RowsResult(self._rows)


class _TransactionSession(_FakeSession):
    def __init__(self) -> None:
        super().__init__(rows=[])
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def commit(self) -> None:
        self.commit_count += 1

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        """``AsyncSession.begin()``: commit on a clean exit; a raise skips the commit (rollback)."""
        yield
        await self.commit()


class _FakeSessionFactory:
    def __init__(self, session: _TransactionSession) -> None:
        self._session = session

    def __call__(self) -> _TransactionSession:
        return self._session


@pytest.mark.asyncio
async def test_artifact_write_projection_requires_the_locked_catalog_version() -> None:
    catalog_updated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session = _FakeSession(rows=[(catalog_updated_at,)])

    def projector(_artifact, existing):
        return existing

    projection = ArtifactReviewMarkerProjection(
        artifact_type="draft_email",
        catalog_updated_at=catalog_updated_at,
        review_resolves_on=frozenset({"sent"}),
        projector=projector,
    )

    locked_projector = await ArtifactStore._lock_artifact_review_marker_projection(
        session,  # type: ignore[arg-type]
        projection,
    )
    assert locked_projector is projector
    sql, params = session.executed[0]
    assert "FOR SHARE" in sql
    assert params == {"artifact_type": "draft_email", "include_archived": False}


@pytest.mark.asyncio
async def test_artifact_write_projection_rejects_a_stale_catalog_version() -> None:
    session = _FakeSession(rows=[(datetime(2026, 1, 2, tzinfo=timezone.utc),)])
    projection = ArtifactReviewMarkerProjection(
        artifact_type="draft_email",
        catalog_updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        review_resolves_on=frozenset({"sent"}),
        projector=None,
    )

    with pytest.raises(RuntimeError, match="changed during artifact persistence"):
        await ArtifactStore._lock_artifact_review_marker_projection(session, projection)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_internal_artifact_projection_requires_catalog_absence() -> None:
    session = _FakeSession(rows=[])
    projection = InternalArtifactPersistenceProjection(artifact_type="approval_request")

    projector = await ArtifactStore._lock_artifact_review_marker_projection(
        session,  # type: ignore[arg-type]
        projection,
    )

    assert projector is None
    sql, params = session.executed[0]
    assert "FOR SHARE" in sql
    assert params == {"artifact_type": "approval_request", "include_archived": False}


@pytest.mark.asyncio
async def test_internal_artifact_projection_rejects_catalog_presence() -> None:
    session = _FakeSession(rows=[(datetime(2026, 1, 1, tzinfo=timezone.utc),)])
    projection = InternalArtifactPersistenceProjection(artifact_type="approval_request")

    with pytest.raises(RuntimeError, match="changed during artifact persistence"):
        await ArtifactStore._lock_artifact_review_marker_projection(session, projection)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_resolve_artifact_review_markers_filters_by_artifact_instance_type() -> None:
    session = _FakeSession(rows=[("conv_b",), ("conv_a",), ("conv_b",)])
    db = make_postgresql_db()
    conversation_ids = await ContentCatalogStore(db)._resolve_artifact_review_markers_in_session(
        session,  # type: ignore[arg-type]
        "draft_email",
    )

    assert conversation_ids == ["conv_b", "conv_a", "conv_b"]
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


@pytest.mark.asyncio
async def test_artifact_type_update_resolves_markers_in_the_catalog_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _TransactionSession()
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)  # type: ignore[assignment]
    row = {
        "id": "artifact-type-id",
        "name": "draft_email",
        "requires_review": False,
        "updated_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    update_row = AsyncMock(return_value=row)
    resolve_markers = AsyncMock(return_value=["conv_a"])
    reproject_markers = AsyncMock()

    class CatalogDouble(CatalogWrites):
        _update_db_artifact_in_session = update_row
        _resolve_artifact_review_markers_in_session = resolve_markers
        _reproject_artifact_review_markers_in_session = reproject_markers

    notified: list[str] = []

    async def capture_notification(conversation_ids) -> None:
        notified.extend(conversation_ids)

    monkeypatch.setattr(catalog_writes, "notify_conversation_streams_changed", capture_notification)

    result = await CatalogDouble(db).update_db_artifact(
        "artifact-type-id",
        "draft_email",
        lambda updated_row: ArtifactReviewMarkerProjection(
            artifact_type="draft_email",
            catalog_updated_at=updated_row["updated_at"],
            review_resolves_on=frozenset(),
            projector=None,
        ),
        requires_review=False,
    )

    assert result == row
    update_row.assert_awaited_once_with(
        session,
        "artifact-type-id",
        requires_review=False,
    )
    resolve_markers.assert_awaited_once_with(session, "draft_email")
    reproject_markers.assert_not_awaited()
    assert session.commit_count == 1
    assert notified == ["conv_a"]
