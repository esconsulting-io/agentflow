from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from framework.database import postgresql as postgresql_module
from framework.database.base import ArtifactData, DatabaseConfig
from framework.database.postgresql import PostgreSQLDatabase
from framework.services import artifact_service as artifact_service_module
from framework.services.artifact_service import ArtifactService, ArtifactStatePermissionError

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
        self.verify_calls: list[tuple[str, str]] = []

    async def get_artifact(self, artifact_id: str) -> ArtifactData | None:
        self.get_calls += 1
        return self.artifact if artifact_id == self.artifact.id else None

    async def verify_conversation_access(self, conversation_id: str, user_id: str) -> bool:
        self.verify_calls.append((conversation_id, user_id))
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
    assert db.verify_calls == [("conv_1", "user_1")]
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
    assert db.verify_calls == [("conv_1", "user_1")]
    assert db.update_states == []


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
