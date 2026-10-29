from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from framework.database.base import ArtifactData, ConversationMarkerData
from framework.services import artifact_review_markers

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _artifact(
    *,
    state: dict | None = None,
    updated_at: datetime | None = None,
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id="art_email_1",
        conversation_id="conv_1",
        artifact_type="draft_email",
        content={"subject": "Renewal follow-up"},
        state=state or {"stream_status": "complete"},
        created_by_part_id="part_1",
        created_at=now,
        updated_at=updated_at or now,
    )


def _spec(**overrides):
    values = {
        "name": "draft_email",
        "requires_review": True,
        "is_active": True,
        "review_resolves_on": ("sent",),
        "label": "Email",
        "summarizer_name": "draft_email",
        "updated_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _marker(**overrides) -> ConversationMarkerData:
    now = datetime.now(timezone.utc)
    values = {
        "id": artifact_review_markers.review_marker_id("conv_1", "art_email_1"),
        "conversation_id": "conv_1",
        "kind": "needs_review",
        "state": "active",
        "source_type": "artifact",
        "source_id": "art_email_1",
        "value": {},
        "created_at": now,
        "updated_at": now,
    }
    values.update(overrides)
    return ConversationMarkerData(**values)


@pytest.fixture(autouse=True)
def _summarizer(monkeypatch):
    monkeypatch.setattr(
        artifact_review_markers,
        "get_summarizer",
        lambda _name: lambda content: {"title": content["subject"]},
    )


def test_projector_creates_exact_active_marker():
    projector = artifact_review_markers.review_marker_projector(_spec())
    assert projector is not None

    marker = projector(_artifact(), None)

    assert marker is not None
    assert marker.id == artifact_review_markers.review_marker_id("conv_1", "art_email_1")
    assert marker.state == "active"
    assert marker.value == {
        "artifact_type": "draft_email",
        "label": "Email",
        "reason": "Review this email before using it.",
        "review_resolves_on": ["sent"],
        "preview": {"title": "Renewal follow-up"},
        "title": "Renewal follow-up",
    }


def test_projector_is_absent_when_review_is_not_required():
    assert (
        artifact_review_markers.review_marker_projector(
            _spec(requires_review=False, review_resolves_on=()),
        )
        is None
    )


@pytest.mark.parametrize("stream_status", ["in_progress", "executing"])
def test_projector_does_not_create_marker_for_pending_stream(stream_status):
    projector = artifact_review_markers.review_marker_projector(_spec())
    assert projector is not None

    assert projector(_artifact(state={"stream_status": stream_status}), None) is None


@pytest.mark.parametrize("stream_status", ["error", "cancelled"])
def test_projector_resolves_terminal_stream(stream_status):
    projector = artifact_review_markers.review_marker_projector(_spec())
    assert projector is not None

    marker = projector(_artifact(state={"stream_status": stream_status}), _marker())

    assert marker is not None
    assert marker.state == "resolved"
    assert marker.resolved_at is not None


def test_projector_requires_existing_marker_for_resolving_action():
    projector = artifact_review_markers.review_marker_projector(_spec())
    assert projector is not None

    with pytest.raises(RuntimeError, match="Review marker projection missing"):
        projector(_artifact(state={"stream_status": "complete", "sent": True}), None)


def test_projector_can_create_resolved_marker_for_already_resolved_artifact():
    projector = artifact_review_markers.review_marker_projector(
        _spec(),
        allow_missing_resolved=True,
    )
    assert projector is not None

    marker = projector(_artifact(state={"stream_status": "complete", "sent": True}), None)

    assert marker is not None
    assert marker.state == "resolved"
    assert marker.resolved_at is not None


def test_projector_keeps_newer_resolved_marker():
    projector = artifact_review_markers.review_marker_projector(_spec(review_resolves_on=("scheduled",)))
    assert projector is not None
    existing = _marker(
        state="resolved",
        resolved_at=datetime(2026, 1, 2),
    )

    marker = projector(
        _artifact(updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc)),
        existing,
    )

    assert marker is existing


def test_viewing_superseded_history_does_not_reopen_its_review():
    projector = artifact_review_markers.review_marker_projector(_spec())
    assert projector is not None
    existing = _marker(
        state="resolved",
        value={"superseded_by_artifact_ids": ["art_email_revision"]},
        resolved_at=datetime(2026, 1, 2),
    )

    marker = projector(
        _artifact(state={"viewed": True}, updated_at=datetime(2026, 1, 3)),
        existing,
    )

    assert marker is existing


def test_projection_carries_exact_catalog_version_and_resolution_policy():
    projection = artifact_review_markers.artifact_review_marker_projection(
        _spec(review_resolves_on=("sent", "scheduled")),
    )

    assert projection.artifact_type == "draft_email"
    assert projection.catalog_updated_at == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert projection.review_resolves_on == frozenset({"sent", "scheduled"})
    assert projection.projector is not None
