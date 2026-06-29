from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.database.base import ArtifactData
from framework.services import artifact_review_markers

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _artifact(
    *,
    state: dict | None = None,
    content: dict | None = None,
    updated_at: datetime | None = None,
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id="art_email_1",
        conversation_id="conv_1",
        artifact_type="draft_email",
        content=content or {"subject": "Renewal follow-up"},
        state=state or {"stream_status": "complete"},
        created_by_part_id="part_1",
        created_at=now,
        updated_at=updated_at or now,
    )


def _spec(**overrides):
    defaults = {
        "requires_review": True,
        "review_resolves_on": ("sent",),
        "label": "Email",
        "summarizer_name": "draft_email",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _patch_dependencies(monkeypatch, *, spec=None, existing_marker=None):
    get_database = AsyncMock(return_value=object())
    get_artifact = AsyncMock(return_value=spec or _spec())
    get_marker = AsyncMock(return_value=existing_marker)
    create_marker = AsyncMock()
    update_marker = AsyncMock()
    resolve_marker = AsyncMock()

    monkeypatch.setattr(artifact_review_markers, "get_database", get_database)
    monkeypatch.setattr(artifact_review_markers, "get_artifact", get_artifact)
    monkeypatch.setattr(artifact_review_markers, "get_event_actions", lambda _artifact_type: frozenset())
    monkeypatch.setattr(
        artifact_review_markers,
        "get_summarizer",
        lambda _name: lambda content: {"title": content.get("subject")},
    )
    monkeypatch.setattr(artifact_review_markers.ConversationService, "get_marker", get_marker)
    monkeypatch.setattr(artifact_review_markers.ConversationService, "create_marker", create_marker)
    monkeypatch.setattr(artifact_review_markers.ConversationService, "update_marker", update_marker)
    monkeypatch.setattr(artifact_review_markers.ConversationService, "resolve_marker", resolve_marker)
    return SimpleNamespace(
        get_database=get_database,
        get_artifact=get_artifact,
        get_marker=get_marker,
        create_marker=create_marker,
        update_marker=update_marker,
        resolve_marker=resolve_marker,
    )


@pytest.mark.asyncio
async def test_sync_review_marker_creates_marker_for_completed_artifact(monkeypatch):
    deps = _patch_dependencies(monkeypatch)

    await artifact_review_markers.sync_review_marker_for_artifact(_artifact())

    deps.create_marker.assert_awaited_once()
    kwargs = deps.create_marker.await_args.kwargs
    assert kwargs["kind"] == "needs_review"
    assert kwargs["conversation_id"] == "conv_1"
    assert kwargs["source_type"] == "artifact"
    assert kwargs["source_id"] == "art_email_1"
    assert kwargs["severity"] == "warning"
    assert kwargs["marker_id"] == artifact_review_markers.review_marker_id("conv_1", "art_email_1")
    assert "artifact_id" not in kwargs["value"]
    assert kwargs["value"]["artifact_type"] == "draft_email"
    assert kwargs["value"]["reason"] == "Review this email before using it."
    assert kwargs["value"]["review_resolves_on"] == ["sent"]
    assert kwargs["value"]["title"] == "Renewal follow-up"
    deps.resolve_marker.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_review_marker_skips_artifact_without_review_requirement(monkeypatch):
    deps = _patch_dependencies(monkeypatch, spec=_spec(requires_review=False, review_resolves_on=()))

    await artifact_review_markers.sync_review_marker_for_artifact(_artifact())

    deps.get_artifact.assert_awaited_once()
    deps.get_marker.assert_not_awaited()
    deps.create_marker.assert_not_awaited()
    deps.update_marker.assert_not_awaited()
    deps.resolve_marker.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_status", ["in_progress", "executing"])
async def test_sync_review_marker_skips_pending_streaming_artifact(monkeypatch, stream_status):
    deps = _patch_dependencies(monkeypatch)

    await artifact_review_markers.sync_review_marker_for_artifact(_artifact(state={"stream_status": stream_status}))

    deps.get_database.assert_not_awaited()
    deps.get_artifact.assert_not_awaited()
    deps.get_marker.assert_not_awaited()
    deps.create_marker.assert_not_awaited()
    deps.update_marker.assert_not_awaited()
    deps.resolve_marker.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_status", ["error", "cancelled"])
async def test_sync_review_marker_resolves_terminal_unusable_streaming_artifact(monkeypatch, stream_status):
    deps = _patch_dependencies(monkeypatch)

    await artifact_review_markers.sync_review_marker_for_artifact(_artifact(state={"stream_status": stream_status}))

    deps.get_database.assert_not_awaited()
    deps.get_artifact.assert_not_awaited()
    deps.get_marker.assert_not_awaited()
    deps.create_marker.assert_not_awaited()
    deps.update_marker.assert_not_awaited()
    deps.resolve_marker.assert_awaited_once_with(artifact_review_markers.review_marker_id("conv_1", "art_email_1"))


@pytest.mark.asyncio
async def test_sync_review_marker_resolves_when_state_action_is_truthy(monkeypatch):
    deps = _patch_dependencies(monkeypatch)

    await artifact_review_markers.sync_review_marker_for_artifact(
        _artifact(state={"stream_status": "complete", "sent": True})
    )

    deps.resolve_marker.assert_awaited_once_with(artifact_review_markers.review_marker_id("conv_1", "art_email_1"))
    deps.create_marker.assert_not_awaited()
    deps.update_marker.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_review_marker_reactivates_existing_marker(monkeypatch):
    existing = SimpleNamespace(id=artifact_review_markers.review_marker_id("conv_1", "art_email_1"))
    deps = _patch_dependencies(monkeypatch, existing_marker=existing)

    await artifact_review_markers.sync_review_marker_for_artifact(_artifact())

    deps.create_marker.assert_not_awaited()
    deps.update_marker.assert_awaited_once()
    assert deps.update_marker.await_args.args[0] == existing.id
    assert deps.update_marker.await_args.kwargs["state"] == "active"
    assert deps.update_marker.await_args.kwargs["clear_resolved_at"] is True


@pytest.mark.asyncio
async def test_sync_review_marker_keeps_resolved_marker_for_unchanged_artifact(monkeypatch):
    resolved_at = datetime(2026, 1, 2)
    artifact_updated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    existing = SimpleNamespace(
        id=artifact_review_markers.review_marker_id("conv_1", "art_email_1"),
        state="resolved",
        resolved_at=resolved_at,
    )
    deps = _patch_dependencies(monkeypatch, spec=_spec(review_resolves_on=("scheduled",)), existing_marker=existing)

    await artifact_review_markers.sync_review_marker_for_artifact(_artifact(updated_at=artifact_updated_at))

    deps.get_marker.assert_awaited_once_with(existing.id)
    deps.create_marker.assert_not_awaited()
    deps.update_marker.assert_not_awaited()
    deps.resolve_marker.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_review_marker_for_event_action(monkeypatch):
    deps = _patch_dependencies(monkeypatch, spec=_spec(review_resolves_on=("sent", "scheduled")))
    monkeypatch.setattr(artifact_review_markers, "get_event_actions", lambda _artifact_type: frozenset({"scheduled"}))

    await artifact_review_markers.resolve_review_marker_for_action(_artifact(), "scheduled")

    deps.resolve_marker.assert_awaited_once_with(artifact_review_markers.review_marker_id("conv_1", "art_email_1"))


@pytest.mark.asyncio
async def test_resolve_review_marker_ignores_state_action(monkeypatch):
    deps = _patch_dependencies(monkeypatch, spec=_spec(review_resolves_on=("sent",)))

    await artifact_review_markers.resolve_review_marker_for_action(_artifact(), "sent")

    deps.get_database.assert_not_awaited()
    deps.get_artifact.assert_not_awaited()
    deps.resolve_marker.assert_not_awaited()
