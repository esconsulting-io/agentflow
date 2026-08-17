from __future__ import annotations

from datetime import datetime, timezone
import uuid

from framework.database.base import ArtifactData
from framework.models.approval_models import ApprovalStatus


def install_approval_artifact_store(monkeypatch) -> dict[str, ArtifactData]:
    """Patch ArtifactService with an in-memory store for approval tests."""
    store: dict[str, ArtifactData] = {}

    async def _create_artifact(
        conversation_id: str,
        artifact_type: str,
        content: dict,
        created_by_part_id: str,
        artifact_id: str | None = None,
        state: dict | None = None,
    ) -> ArtifactData:
        now = datetime.now(timezone.utc)
        artifact = ArtifactData(
            id=artifact_id or f"art_{uuid.uuid4().hex[:12]}",
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=content,
            state=state or {},
            created_by_part_id=created_by_part_id,
            updated_by_part_id=None,
            created_at=now,
            updated_at=now,
        )
        store[artifact.id] = artifact
        return artifact

    async def _get_artifact(artifact_id: str) -> ArtifactData | None:
        return store.get(artifact_id)

    async def _get_artifacts_by_type(
        artifact_type: str,
        conversation_id: str | None = None,
    ) -> list[ArtifactData]:
        return [
            artifact
            for artifact in store.values()
            if artifact.artifact_type == artifact_type
            and (conversation_id is None or artifact.conversation_id == conversation_id)
        ]

    async def _update_artifact_state(
        artifact_id: str,
        state: dict,
    ) -> ArtifactData | None:
        artifact = store.get(artifact_id)
        if artifact is None:
            return None
        artifact.state = {**artifact.state, **state}
        artifact.updated_at = datetime.now(timezone.utc)
        store[artifact_id] = artifact
        return artifact

    async def _update_artifact_state_if_matches(
        artifact_id: str,
        state: dict,
        expected_state: dict,
        *,
        expected_content: dict | None = None,
    ) -> tuple[ArtifactData | None, dict, bool]:
        artifact = store.get(artifact_id)
        if artifact is None:
            return None, {}, False
        previous_state = dict(artifact.state)
        content_matches = expected_content is None or artifact.content == expected_content
        state_matches = all(previous_state.get(key) == value for key, value in expected_state.items())
        if not content_matches or not state_matches:
            return artifact, previous_state, False
        artifact.state = {**artifact.state, **state}
        artifact.updated_at = datetime.now(timezone.utc)
        store[artifact_id] = artifact
        return artifact, previous_state, True

    async def _update_approval_artifact_state_if_pending(
        artifact_id: str,
        state: dict,
    ) -> tuple[ArtifactData | None, bool]:
        artifact, _previous_state, matched = await _update_artifact_state_if_matches(
            artifact_id,
            state,
            {"status": ApprovalStatus.PENDING.value},
        )
        return artifact, matched

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.create_artifact",
        _create_artifact,
    )
    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )
    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifacts_by_type",
        _get_artifacts_by_type,
    )
    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.update_artifact_state",
        _update_artifact_state,
    )
    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.update_artifact_state_if_matches",
        _update_artifact_state_if_matches,
    )
    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.update_approval_artifact_state_if_pending",
        _update_approval_artifact_state_if_pending,
    )
    return store
