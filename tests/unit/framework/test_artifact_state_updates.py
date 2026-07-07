from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from framework.artifacts.specs import ArtifactContentValidationError, ArtifactStateValidationError
from framework.database import postgresql as postgresql_module
from framework.database.base import ArtifactData, DatabaseConfig
from framework.database.postgresql import PostgreSQLDatabase
from framework.services import artifact_service as artifact_service_module
from framework.services.artifact_service import (
    APPROVAL_ARTIFACT_TYPE,
    ArtifactContentPermissionError,
    ArtifactService,
    ArtifactStatePermissionError,
)

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _artifact(state: dict[str, Any], artifact_type: str = "draft_email") -> ArtifactData:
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


def _approval_artifact(artifact_id: str, content: dict[str, Any]) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=artifact_id,
        conversation_id="conv_1",
        artifact_type=APPROVAL_ARTIFACT_TYPE,
        content=content,
        state={"status": "pending"},
        created_by_part_id="part_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


class _FakeArtifactDatabase:
    def __init__(self, artifact_type: str = "draft_email") -> None:
        self.artifact = _artifact(
            {"concurrent": "keep"},
            artifact_type=artifact_type,
        )
        self.get_calls = 0
        self.update_states: list[dict[str, Any]] = []
        self.system_events: list[dict[str, Any]] = []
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

    async def update_artifact_state(self, artifact_id: str, state: dict[str, Any]) -> ArtifactData | None:
        artifact, _previous = await self.update_artifact_state_and_system_events(artifact_id, state, [])
        return artifact

    async def _apply_state_with_events(
        self,
        state: dict[str, Any],
        previous: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        system_event_builder=None,
    ) -> ArtifactData:
        self.update_states.append(dict(state))
        self.artifact = _artifact({**previous, **state}, artifact_type=self.artifact.artifact_type)
        if system_event_builder is not None:
            resolved = await system_event_builder(self.artifact, previous)
            self.system_events = [*resolved, *system_events]
        else:
            self.system_events = list(system_events)
        return self.artifact

    async def update_artifact_state_and_system_events(
        self,
        artifact_id: str,
        state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        system_event_builder=None,
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        previous = dict(self.artifact.state)
        self.artifact = await self._apply_state_with_events(
            state,
            previous,
            system_events,
            system_event_builder=system_event_builder,
        )
        return self.artifact, previous

    async def update_artifact_state_and_system_events_if_matches(
        self,
        artifact_id: str,
        state: dict[str, Any],
        expected_state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        system_event_builder=None,
    ) -> tuple[ArtifactData | None, dict[str, Any], bool]:
        previous = dict(self.artifact.state)
        if not all(previous.get(key) == value for key, value in expected_state.items()):
            return self.artifact, previous, False
        self.artifact = await self._apply_state_with_events(
            state,
            previous,
            system_events,
            system_event_builder=system_event_builder,
        )
        return self.artifact, previous, True


def _patch_artifact_service_database(monkeypatch: pytest.MonkeyPatch, db: _FakeArtifactDatabase) -> None:
    async def _get_database() -> _FakeArtifactDatabase:
        return db

    async def _sync_review_marker(_artifact: ArtifactData | None) -> None:
        return None

    async def _load_artifact_context_spec(_db: _FakeArtifactDatabase, _artifact_type: str):
        return None, None

    monkeypatch.setattr(artifact_service_module, "get_database", _get_database)
    monkeypatch.setattr(artifact_service_module, "_load_artifact_context_spec", _load_artifact_context_spec)
    monkeypatch.setattr(artifact_service_module, "_build_artifact_summary_events", AsyncMock(return_value=[]))
    monkeypatch.setattr(ArtifactService, "_sync_review_marker", staticmethod(_sync_review_marker))


async def test_list_approval_requests_skips_malformed_approval_artifacts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid = _approval_artifact(
        "approval_valid",
        {
            "tool_id": "gmail.send",
            "tool_name": "send_email",
            "arguments": {"to": "justin@example.com"},
            "timestamp": "2026-07-04T00:00:00+00:00",
        },
    )
    malformed = _approval_artifact(
        "approval_malformed",
        {
            "tool_name": "send_email",
            "arguments": {},
        },
    )
    get_artifacts = AsyncMock(return_value=[malformed, valid])
    monkeypatch.setattr(ArtifactService, "get_artifacts_by_type", get_artifacts)

    requests = await ArtifactService.list_approval_requests(conversation_id="conv_1")

    assert [request.id for request in requests] == ["approval_valid"]
    assert requests[0].tool_id == "gmail.send"
    get_artifacts.assert_awaited_once_with(APPROVAL_ARTIFACT_TYPE, conversation_id="conv_1")
    with pytest.raises(KeyError):
        ArtifactService.approval_request_from_artifact(malformed)


async def test_artifact_service_state_update_passes_only_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeArtifactDatabase()
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_state("art_1", {"active": True})

    assert db.get_calls == 0
    assert db.update_states == [{"active": True}]


async def test_artifact_service_action_state_records_transition_events(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact(
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
        artifact_type="draft_email",
    )
    _patch_artifact_service_database(monkeypatch, db)
    spec = SimpleNamespace(label="Email draft", actions={"sent": "sent_at"})

    async def _load_artifact_context_spec(_db: _FakeArtifactDatabase, _artifact_type: str):
        return spec, lambda _content: {"subject": "Hello"}

    monkeypatch.setattr(artifact_service_module, "_load_artifact_context_spec", _load_artifact_context_spec)

    updated = await ArtifactService.update_artifact_state_and_record_action_events(
        "art_1",
        {"sent": False, "sent_at": None},
    )

    assert updated is not None
    assert updated.state["sent"] is False
    assert db.update_states == [{"sent": False, "sent_at": None}]
    assert len(db.system_events) == 1
    event = db.system_events[0]
    assert event["part_id"] == "ctx_action_art_1_sent"
    assert event["extra_metadata"]["trigger_type"] == "artifact_action"
    assert 'action="sent"' in event["content"]
    assert "false" in event["content"]


def test_artifact_action_event_builder_does_not_mutate_summarizer_result() -> None:
    spec = SimpleNamespace(label="Email draft", actions={"sent": "sent_at"})
    artifact = _content_artifact("draft_email", {"subject": "Hello"})
    shared_summary = {"subject": "Hello"}

    events = artifact_service_module._build_artifact_action_events_from_spec(
        spec,
        lambda _content: shared_summary,
        artifact,
        {"sent": False},
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
    )

    assert len(events) == 1
    assert shared_summary == {"subject": "Hello"}
    assert events[0]["part_id"] == "ctx_action_art_1_sent"


async def test_artifact_service_conditional_action_state_records_events_when_state_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact(
        {"sent": False, "sending": True, "sending_at": "claim_1"},
        artifact_type="draft_email",
    )
    _patch_artifact_service_database(monkeypatch, db)
    spec = SimpleNamespace(label="Email draft", actions={"sent": "sent_at"})

    async def _load_artifact_context_spec(_db: _FakeArtifactDatabase, _artifact_type: str):
        return spec, lambda _content: {"subject": "Hello"}

    monkeypatch.setattr(artifact_service_module, "_load_artifact_context_spec", _load_artifact_context_spec)

    artifact, previous, updated = await ArtifactService.update_artifact_state_and_record_action_events_if_matches(
        "art_1",
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z", "sending": False},
        {"sending": True, "sending_at": "claim_1"},
        system_events=(
            {
                "part_id": "ctx_action_art_1_explicit",
                "content": "<system_event>explicit</system_event>",
                "extra_metadata": {"trigger_type": "artifact_action"},
            },
        ),
    )

    assert updated is True
    assert previous["sending_at"] == "claim_1"
    assert artifact is not None
    assert artifact.state["sent"] is True
    assert db.update_states == [{"sent": True, "sent_at": "2026-03-29T12:00:00Z", "sending": False}]
    assert len(db.system_events) == 2
    assert 'action="sent"' in db.system_events[0]["content"]
    assert db.system_events[1]["part_id"] == "ctx_action_art_1_explicit"


async def test_artifact_service_conditional_action_state_skips_events_when_state_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact(
        {"sent": False, "sending": True, "sending_at": "claim_2"},
        artifact_type="draft_email",
    )
    _patch_artifact_service_database(monkeypatch, db)

    artifact, previous, updated = await ArtifactService.update_artifact_state_and_record_action_events_if_matches(
        "art_1",
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z", "sending": False},
        {"sending": True, "sending_at": "claim_1"},
    )

    assert updated is False
    assert artifact is not None
    assert previous["sending_at"] == "claim_2"
    assert db.update_states == []
    assert db.system_events == []


async def test_artifact_service_action_state_skips_unchanged_action(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact(
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
        artifact_type="draft_email",
    )
    _patch_artifact_service_database(monkeypatch, db)
    spec = SimpleNamespace(label="Email draft", actions={"sent": "sent_at"})

    async def _load_artifact_context_spec(_db: _FakeArtifactDatabase, _artifact_type: str):
        return spec, lambda _content: {"subject": "Hello"}

    monkeypatch.setattr(artifact_service_module, "_load_artifact_context_spec", _load_artifact_context_spec)

    await ArtifactService.update_artifact_state_and_record_action_events(
        "art_1",
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z", "panel_open": False},
    )

    assert db.update_states == [{"sent": True, "sent_at": "2026-03-29T12:00:00Z", "panel_open": False}]
    assert db.system_events == []


async def test_artifact_service_user_state_update_passes_only_delta_after_access_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_state_for_user("art_1", {"active": True}, "user_1")

    assert db.get_calls == 1
    assert db.verify_calls == [("conv_1", "user_1", "editor")]
    assert db.update_states == [{"active": True}]


@pytest.mark.parametrize(
    ("artifact_type", "state_delta", "forbidden_keys"),
    [
        ("automation", {"last_operation": "pause"}, ["last_operation"]),
        ("automation", {"last_operation_at": "2026-06-05T12:00:00+00:00"}, ["last_operation_at"]),
        ("automation", {"launched": True}, ["launched"]),
        ("automation", {"paused": False}, ["paused"]),
        ("automation", {"deleted": False}, ["deleted"]),
        ("automation", {"sync_status": "synced"}, ["sync_status"]),
        ("automation", {"last_error": "Failed"}, ["last_error"]),
        ("draft_email", {"stream_status": "complete"}, ["stream_status"]),
        ("draft_email", {"status_label": "Done"}, ["status_label"]),
        ("draft_email", {"progress_phase": "finalizing"}, ["progress_phase"]),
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
        await ArtifactService.update_artifact_state_for_user("art_1", state_delta, "user_1")

    assert exc_info.value.artifact_type == artifact_type
    assert exc_info.value.forbidden_keys == forbidden_keys
    assert db.verify_calls == [("conv_1", "user_1", "editor")]
    assert db.update_states == []


async def test_artifact_service_action_state_rejects_non_boolean_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact({"sent": False}, artifact_type="draft_email")
    _patch_artifact_service_database(monkeypatch, db)
    spec = SimpleNamespace(label="Email draft", actions={"sent": "sent_at"})

    async def _load_artifact_context_spec(_db: _FakeArtifactDatabase, _artifact_type: str):
        return spec, lambda _content: {"subject": "Hello"}

    monkeypatch.setattr(artifact_service_module, "_load_artifact_context_spec", _load_artifact_context_spec)

    with pytest.raises(ArtifactStateValidationError) as exc_info:
        await ArtifactService.update_artifact_state_and_record_action_events("art_1", {"sent": "false"})

    assert exc_info.value.type_name == "draft_email"
    assert exc_info.value.errors[0]["loc"] == ("sent",)


class _FakeContentDatabase:
    """Fake DB that records the content actually handed to the persistence layer."""

    def __init__(self, artifact: ArtifactData) -> None:
        self.artifact = artifact
        self.persisted_content: dict[str, Any] | None = None
        self.locked_content: dict[str, Any] | None = None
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
        return await self.update_artifact_content_with_system_events(artifact_id, content, updated_by_part_id, [])

    async def update_artifact_content_with_system_events(
        self,
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        system_events: Sequence[dict[str, Any]] = (),
        expected_version: int | None = None,
        preserve_content_keys: Sequence[str] = (),
        *,
        system_event_builder=None,
    ) -> ArtifactData:
        if preserve_content_keys:
            current_content = self.locked_content
            if current_content is None:
                current_content = self.artifact.content if isinstance(self.artifact.content, dict) else {}
            preserved_content = {key: current_content[key] for key in preserve_content_keys if key in current_content}
            content = {**content, **preserved_content}
        self.persisted_content = content
        self.artifact = _artifact_with(self.artifact, content=content)
        if system_event_builder is not None:
            await system_event_builder(self.artifact)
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


async def test_user_content_update_preserves_locked_server_managed_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeContentDatabase(
        _content_artifact("podcast_episode", {"title": "Ep 1", "audio_file_id": "att_old"}),
    )
    db.locked_content = {"title": "Ep 1", "audio_file_id": "att_regenerated"}
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content={"title": "Ep 1 (edited)"},
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert db.persisted_content is not None
    assert db.persisted_content["title"] == "Ep 1 (edited)"
    assert db.persisted_content["audio_file_id"] == "att_regenerated"


async def test_user_content_update_builds_summary_with_current_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeContentDatabase(_content_artifact("podcast_episode", {"title": "Ep 1"}))
    _patch_artifact_service_database(monkeypatch, db)
    seen_databases: list[_FakeContentDatabase] = []

    async def _load_artifact_context_spec(
        db_arg: _FakeContentDatabase,
        _artifact_type: str,
    ) -> tuple[None, None]:
        seen_databases.append(db_arg)
        return None, None

    monkeypatch.setattr(artifact_service_module, "_load_artifact_context_spec", _load_artifact_context_spec)

    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content={"title": "Ep 1 (edited)"},
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert seen_databases == [db]


async def test_user_content_update_validates_against_content_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import BaseModel

    from framework.artifacts import specs

    class StrictContent(BaseModel):
        content: str

    monkeypatch.setitem(specs._CONTENT_SCHEMAS, "test_content_validation", StrictContent)

    db = _FakeContentDatabase(_content_artifact("test_content_validation", {"content": "# Body"}))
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

    async def execute(self, _stmt: object, *_args: object, **_kwargs: object) -> _ScalarResult:
        return _ScalarResult(self.artifact)

    async def commit(self) -> None:
        self.committed = True


class _BumpFailingSession:
    async def execute(self, _stmt: object, *_args: object, **_kwargs: object) -> None:
        raise SQLAlchemyError("conversation bump failed")


def _db_artifact(
    *,
    artifact_type: str = "draft_plan",
    content: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id="art_1",
        conversation_id="conv_1",
        artifact_type=artifact_type,
        content=content or {},
        state=state or {},
        created_by_part_id="part_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


async def test_postgres_state_update_normalizes_after_locked_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(
        artifact_type="automation",
        state={"last_operation": "pause", "paused": True, "concurrent": "keep"},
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

    artifact, previous = await database._update_artifact_state_locked("art_1", {"paused": False})

    assert previous == {"last_operation": "pause", "paused": True, "concurrent": "keep"}
    assert normalize_calls == [
        (
            "automation",
            {"last_operation": "pause", "paused": False, "concurrent": "keep"},
        )
    ]
    assert session.committed is True
    assert db_artifact.state == {
        "last_operation": "pause",
        "paused": False,
        "concurrent": "keep",
        "normalized": True,
    }
    assert artifact is not None
    assert artifact.state == db_artifact.state


async def test_postgres_state_action_update_notifies_conversation_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(state={"sent": False})
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    upsert = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr(database, "_upsert_system_events_or_bump_conversation_activity", upsert)
    monkeypatch.setattr(postgresql_module, "notify_conversation_stream_changed", notify)

    artifact, previous = await database.update_artifact_state_and_system_events(
        "art_1",
        {"sent": True},
    )

    assert previous == {"sent": False}
    assert artifact is not None
    assert artifact.state == {"sent": True}
    assert session.committed is True
    upsert.assert_awaited_once()
    notify.assert_awaited_once_with("conv_1")


async def test_postgres_system_event_only_update_notifies_conversation_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(state={"sent": True})
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    upsert = AsyncMock()
    notify = AsyncMock()
    system_events = (
        {
            "part_id": "ctx_action_art_1_sent",
            "content": "<system_events><artifact_action>sent</artifact_action></system_events>",
            "extra_metadata": {"trigger_type": "artifact_action"},
        },
    )
    monkeypatch.setattr(database, "_upsert_system_event_parts", upsert)
    monkeypatch.setattr(postgresql_module, "notify_conversation_stream_changed", notify)

    artifact, previous = await database.update_artifact_state_and_system_events(
        "art_1",
        {"sent": True},
        system_events=system_events,
    )

    assert previous == {"sent": True}
    assert artifact is not None
    assert session.committed is True
    upsert.assert_awaited_once()
    notify.assert_awaited_once_with("conv_1")


async def test_postgres_content_update_rejects_missing_expected_version() -> None:
    db_artifact = _db_artifact(
        artifact_type="draft_plan",
        content={"steps": []},
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    with pytest.raises(ValueError, match="version is None, expected 1"):
        await database.update_artifact_content(
            "art_1",
            {"version": 2, "steps": []},
            "part_2",
            expected_version=1,
        )

    assert session.committed is False


async def test_postgres_content_merge_preserves_keys_changed_since_base() -> None:
    db_artifact = _db_artifact(
        content={
            "title": "User edited title",
            "html": "",
            "source_summary": None,
            "custom_note": "keep me",
        },
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    await database.update_artifact_content(
        "art_1",
        {"title": "Generated title", "html": "<html></html>", "source_summary": "Generated summary"},
        "part_2",
        merge_content=True,
        merge_content_base={"title": "HTML Canvas", "html": "", "source_summary": None},
    )

    assert db_artifact.content == {
        "title": "User edited title",
        "html": "<html></html>",
        "source_summary": "Generated summary",
        "custom_note": "keep me",
    }
    assert session.committed is True


async def test_postgres_content_update_can_skip_parent_conversation_touch(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(content={"title": "Draft"})
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    touch_calls: list[str] = []

    async def _bump_conversation_activity_for_artifact(_session: Any, conversation_id: str) -> None:
        touch_calls.append(conversation_id)

    monkeypatch.setattr(database, "_bump_conversation_activity_for_artifact", _bump_conversation_activity_for_artifact)

    await database.update_artifact_content(
        "art_1",
        {"title": "Streaming draft"},
        "part_2",
        bump_conversation_activity=False,
    )

    assert db_artifact.content == {"title": "Streaming draft"}
    assert session.committed is True
    assert touch_calls == []


async def test_artifact_conversation_activity_bump_is_best_effort() -> None:
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )

    await database._bump_conversation_activity_for_artifact(_BumpFailingSession(), "conv_1")


async def test_postgres_content_merge_treats_missing_base_key_as_conflict_with_current_null() -> None:
    db_artifact = _db_artifact(
        content={
            "title": "Podcast",
            "audio_file_id": None,
        },
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    await database.update_artifact_content(
        "art_1",
        {"audio_file_id": "file_generated", "audio_filename": "episode.mp3"},
        "part_2",
        merge_content=True,
        merge_content_base={"title": "Podcast"},
    )

    assert db_artifact.content == {
        "title": "Podcast",
        "audio_file_id": None,
        "audio_filename": "episode.mp3",
    }
    assert session.committed is True


async def test_postgres_conditional_state_update_normalizes_after_matched_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_artifact = _db_artifact(
        artifact_type="automation",
        state={"last_operation": "pause", "paused": True, "concurrent": "keep"},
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
        {"paused": False},
        {"last_operation": "pause"},
    )

    assert previous == {"last_operation": "pause", "paused": True, "concurrent": "keep"}
    assert updated is True
    assert normalize_calls == [
        (
            "automation",
            {"last_operation": "pause", "paused": False, "concurrent": "keep"},
        )
    ]
    assert session.committed is True
    assert db_artifact.state == {
        "last_operation": "pause",
        "paused": False,
        "concurrent": "keep",
        "normalized": True,
    }
    assert artifact is not None
    assert artifact.state == db_artifact.state


async def test_postgres_content_update_appends_explicit_system_events_to_builder_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_artifact = _db_artifact(content={"version": 1}, state={"status": "draft"})
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    builder_event = {"part_id": "ctx_summary", "content": "<system_event>summary</system_event>"}
    explicit_event = {"part_id": "ctx_explicit", "content": "<system_event>explicit</system_event>"}
    recorded_events: list[dict[str, Any]] = []

    async def _record_events(
        _session: _FakeSession,
        *,
        conversation_id: str,
        system_events: Sequence[dict[str, Any]],
    ) -> None:
        assert conversation_id == "conv_1"
        recorded_events.extend(system_events)

    async def _builder(updated_artifact: ArtifactData) -> list[dict[str, Any]]:
        assert updated_artifact.content == {"version": 2}
        return [builder_event]

    monkeypatch.setattr(database, "_upsert_system_events_or_bump_conversation_activity", _record_events)

    await database.update_artifact_content_with_system_events(
        "art_1",
        {"version": 2},
        "part_2",
        system_events=(explicit_event,),
        system_event_builder=_builder,
    )

    assert recorded_events == [builder_event, explicit_event]
    assert session.committed is True


async def test_postgres_content_update_preserves_keys_from_locked_row(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(content={"title": "Ep 1", "audio_file_id": "att_locked"})
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    async def _record_events(
        _session: _FakeSession,
        *,
        conversation_id: str,
        system_events: Sequence[dict[str, Any]],
    ) -> None:
        assert conversation_id == "conv_1"
        assert list(system_events) == []

    monkeypatch.setattr(database, "_upsert_system_events_or_bump_conversation_activity", _record_events)

    await database.update_artifact_content_with_system_events(
        "art_1",
        {"title": "Ep 1 (edited)", "audio_file_id": "att_stale"},
        "part_2",
        preserve_content_keys=("audio_file_id",),
    )

    assert db_artifact.content == {"title": "Ep 1 (edited)", "audio_file_id": "att_locked"}
    assert session.committed is True


async def test_postgres_content_state_update_appends_explicit_system_events_to_builder_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_artifact = _db_artifact(content={"version": 1}, state={"status": "draft"})
    session = _FakeSession(db_artifact)
    database = PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    builder_event = {"part_id": "ctx_summary", "content": "<system_event>summary</system_event>"}
    explicit_event = {"part_id": "ctx_explicit", "content": "<system_event>explicit</system_event>"}
    recorded_events: list[dict[str, Any]] = []

    async def _record_events(
        _session: _FakeSession,
        *,
        conversation_id: str,
        system_events: Sequence[dict[str, Any]],
    ) -> None:
        assert conversation_id == "conv_1"
        recorded_events.extend(system_events)

    async def _builder(updated_artifact: ArtifactData) -> list[dict[str, Any]]:
        assert updated_artifact.content == {"version": 2}
        assert updated_artifact.state["status"] == "published"
        return [builder_event]

    monkeypatch.setattr(postgresql_module, "normalize_artifact_state", lambda _type_name, state: state)
    monkeypatch.setattr(database, "_upsert_system_events_or_bump_conversation_activity", _record_events)

    await database.update_artifact_content_state_with_system_events(
        "art_1",
        {"version": 2},
        {"status": "published"},
        "part_2",
        system_events=(explicit_event,),
        system_event_builder=_builder,
    )

    assert recorded_events == [builder_event, explicit_event]
    assert session.committed is True
