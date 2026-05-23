from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from framework.artifacts.specs import ArtifactContentValidationError
from framework.database import postgresql as postgresql_module
from framework.database.base import ArtifactData, DatabaseConfig
from framework.database.postgresql import PostgreSQLDatabase
from framework.services import artifact_service as artifact_service_module
from framework.services.artifact_service import (
    ArtifactContentPermissionError,
    ArtifactService,
    ArtifactStatePermissionError,
)

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _artifact(state: dict[str, Any], artifact_type: str = "draft_agent_automation") -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id="art_1",
        conversation_id="conv_1",
        artifact_type=artifact_type,
        content={},
        state=state,
        created_by_part_id="part_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


class _FakeArtifactDatabase:
    def __init__(self, artifact_type: str = "draft_agent_automation") -> None:
        self.artifact = _artifact(
            {"status": "paused", "active": False, "concurrent": "keep"},
            artifact_type=artifact_type,
        )
        self.get_calls = 0
        self.update_states: list[dict[str, Any]] = []
        self.verify_calls: list[tuple[str, str, str]] = []

    async def get_artifact(self, artifact_id: str) -> ArtifactData | None:
        self.get_calls += 1
        return self.artifact if artifact_id == self.artifact.id else None

    async def verify_conversation_access(
        self,
        conversation_id: str,
        user_id: str,
        *,
        required_access_level: str = "viewer",
    ) -> bool:
        self.verify_calls.append((conversation_id, user_id, required_access_level))
        return True

    async def update_artifact_state_with_previous(
        self,
        artifact_id: str,
        state: dict[str, Any],
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        self.update_states.append(dict(state))
        previous = dict(self.artifact.state)
        self.artifact = _artifact({**previous, **state})
        return self.artifact, previous


def _patch_artifact_service_database(monkeypatch: pytest.MonkeyPatch, db: _FakeArtifactDatabase) -> None:
    async def _get_database() -> _FakeArtifactDatabase:
        return db

    async def _sync_review_marker(_artifact: ArtifactData | None) -> None:
        return None

    monkeypatch.setattr(artifact_service_module, "get_database", _get_database)
    monkeypatch.setattr(ArtifactService, "_sync_review_marker", staticmethod(_sync_review_marker))


async def test_artifact_service_state_update_with_previous_passes_only_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeArtifactDatabase()
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_state_with_previous("art_1", {"active": True})

    assert db.get_calls == 0
    assert db.update_states == [{"active": True}]


async def test_artifact_service_user_state_update_passes_only_delta_after_access_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase()
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_state_for_user_with_previous("art_1", {"active": True}, "user_1")

    assert db.get_calls == 1
    assert db.verify_calls == [("conv_1", "user_1", "editor")]
    assert db.update_states == [{"active": True}]


@pytest.mark.parametrize(
    ("artifact_type", "state_delta", "forbidden_keys"),
    [
        ("draft_agent_automation", {"automation_id": "journey_1"}, ["automation_id"]),
        ("draft_agent_automation", {"trigger_id": "trigger_1"}, ["trigger_id"]),
        ("draft_scheduled_task", {"scheduled_task_uuid": "task_1"}, ["scheduled_task_uuid"]),
    ],
)
async def test_artifact_service_user_state_update_rejects_server_managed_linkage_keys(
    monkeypatch: pytest.MonkeyPatch,
    artifact_type: str,
    state_delta: dict[str, Any],
    forbidden_keys: list[str],
) -> None:
    db = _FakeArtifactDatabase(artifact_type=artifact_type)
    _patch_artifact_service_database(monkeypatch, db)

    with pytest.raises(ArtifactStatePermissionError) as exc_info:
        await ArtifactService.update_artifact_state_for_user_with_previous("art_1", state_delta, "user_1")

    assert exc_info.value.artifact_type == artifact_type
    assert exc_info.value.forbidden_keys == forbidden_keys
    assert db.verify_calls == [("conv_1", "user_1", "editor")]
    assert db.update_states == []


class _FakeContentDatabase:
    """Fake DB that records the content actually handed to the persistence layer."""

    def __init__(self, artifact: ArtifactData) -> None:
        self.artifact = artifact
        self.persisted_content: dict[str, Any] | None = None
        self.verify_calls: list[tuple[str, str, str]] = []

    async def get_artifact(self, artifact_id: str) -> ArtifactData | None:
        return self.artifact if artifact_id == self.artifact.id else None

    async def verify_conversation_access(
        self,
        conversation_id: str,
        user_id: str,
        *,
        required_access_level: str = "viewer",
    ) -> bool:
        self.verify_calls.append((conversation_id, user_id, required_access_level))
        return True

    async def update_artifact_content(
        self,
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
    ) -> ArtifactData:
        self.persisted_content = content
        self.artifact = _artifact_with(self.artifact, content=content)
        return self.artifact


def _artifact_with(base: ArtifactData, *, content: dict[str, Any]) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=base.id,
        conversation_id=base.conversation_id,
        artifact_type=base.artifact_type,
        content=content,
        state=base.state,
        created_by_part_id=base.created_by_part_id,
        updated_by_part_id=base.updated_by_part_id,
        created_at=now,
        updated_at=now,
    )


def _content_artifact(artifact_type: str, content: dict[str, Any]) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id="art_1",
        conversation_id="conv_1",
        artifact_type=artifact_type,
        content=content,
        state={},
        created_by_part_id="part_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


async def test_user_content_update_rejects_server_managed_content_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: a user cannot overwrite backend-owned ``podcast_episode`` keys.

    Pristine es/main had no ``_preserve_server_managed_content`` — a user
    PATCH could clobber ``audio_file_id`` and orphan the rendered MP3.
    """
    db = _FakeContentDatabase(
        _content_artifact("podcast_episode", {"title": "Ep 1", "audio_file_id": "att_real"}),
    )
    _patch_artifact_service_database(monkeypatch, db)

    with pytest.raises(ArtifactContentPermissionError) as exc_info:
        await ArtifactService.update_artifact_content_for_user(
            artifact_id="art_1",
            content={"title": "Ep 1", "audio_file_id": "att_hijacked"},
            updated_by_part_id="user_1",
            user_id="user_1",
        )

    assert exc_info.value.forbidden_keys == ["audio_file_id"]
    assert db.verify_calls == [("conv_1", "user_1", "editor")]
    assert db.persisted_content is None


async def test_user_content_update_preserves_unspecified_server_managed_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeContentDatabase(
        _content_artifact("podcast_episode", {"title": "Ep 1", "audio_file_id": "att_real"}),
    )
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content={"title": "Ep 1 (edited)"},
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert db.persisted_content is not None
    assert db.verify_calls == [("conv_1", "user_1", "editor")]
    assert db.persisted_content["title"] == "Ep 1 (edited)"
    assert db.persisted_content["audio_file_id"] == "att_real"


async def test_user_content_update_validates_against_content_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: schema-violating content is rejected, not silently persisted.

    Pristine es/main had no ``normalize_artifact_content`` on the user path,
    so a ``report`` with no ``content`` body persisted unchecked.
    """
    db = _FakeContentDatabase(_content_artifact("report", {"title": "R", "content": "# Body"}))
    _patch_artifact_service_database(monkeypatch, db)

    with pytest.raises(ArtifactContentValidationError):
        await ArtifactService.update_artifact_content_for_user(
            artifact_id="art_1",
            content={"title": "No body"},
            updated_by_part_id="user_1",
            user_id="user_1",
        )

    assert db.persisted_content is None


class _ScalarResult:
    def __init__(self, artifact: Any) -> None:
        self.artifact = artifact

    def scalar_one_or_none(self) -> Any:
        return self.artifact


class _FakeSession:
    def __init__(self, artifact: Any) -> None:
        self.artifact = artifact
        self.committed = False

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def execute(self, _stmt: object) -> _ScalarResult:
        return _ScalarResult(self.artifact)

    async def commit(self) -> None:
        self.committed = True


async def test_postgres_state_update_normalizes_after_locked_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    db_artifact = SimpleNamespace(
        id="art_1",
        conversation_id="conv_1",
        artifact_type="draft_agent_automation",
        content={},
        state={"status": "paused", "active": False, "concurrent": "keep"},
        created_by_part_id="part_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    normalize_calls: list[tuple[str, dict[str, Any]]] = []

    def _normalize_artifact_state(type_name: str, state: dict[str, Any]) -> dict[str, Any]:
        normalize_calls.append((type_name, dict(state)))
        return {**state, "normalized": True}

    monkeypatch.setattr(postgresql_module, "normalize_artifact_state", _normalize_artifact_state)

    artifact, previous = await database._update_artifact_state_locked("art_1", {"active": True})

    assert previous == {"status": "paused", "active": False, "concurrent": "keep"}
    assert normalize_calls == [
        (
            "draft_agent_automation",
            {"status": "paused", "active": True, "concurrent": "keep"},
        )
    ]
    assert session.committed is True
    assert db_artifact.state == {"status": "paused", "active": True, "concurrent": "keep", "normalized": True}
    assert artifact is not None
    assert artifact.state == db_artifact.state


async def test_postgres_conditional_state_update_normalizes_after_matched_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(timezone.utc)
    db_artifact = SimpleNamespace(
        id="art_1",
        conversation_id="conv_1",
        artifact_type="draft_agent_automation",
        content={},
        state={"status": "paused", "active": False, "concurrent": "keep"},
        created_by_part_id="part_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    normalize_calls: list[tuple[str, dict[str, Any]]] = []

    def _normalize_artifact_state(type_name: str, state: dict[str, Any]) -> dict[str, Any]:
        normalize_calls.append((type_name, dict(state)))
        return {**state, "normalized": True}

    monkeypatch.setattr(postgresql_module, "normalize_artifact_state", _normalize_artifact_state)

    artifact, previous, updated = await database.update_artifact_state_if_matches(
        "art_1",
        {"active": True},
        {"status": "paused"},
    )

    assert previous == {"status": "paused", "active": False, "concurrent": "keep"}
    assert updated is True
    assert normalize_calls == [
        (
            "draft_agent_automation",
            {"status": "paused", "active": True, "concurrent": "keep"},
        )
    ]
    assert session.committed is True
    assert db_artifact.state == {"status": "paused", "active": True, "concurrent": "keep", "normalized": True}
    assert artifact is not None
    assert artifact.state == db_artifact.state
