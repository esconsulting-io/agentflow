"""Atomic finalization for Settings-authored custom artifacts."""

from __future__ import annotations

from typing import cast
import uuid

from pydantic import ValidationError
from sqlalchemy import select, update

from framework.artifacts.custom_renderer import (
    CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY,
    CUSTOM_ARTIFACT_DRAFT_TYPE,
    CustomArtifactAuthoringContext,
    CustomArtifactDefinition,
    CustomArtifactDraftState,
    build_custom_artifact_teaching_prompt,
)
from framework.database.connection import get_async_session
from framework.database.migration_models import ArtifactInstance, ArtifactModel, Conversation, ConversationMarker
from framework.services.artifact_review_markers import review_marker_id
from framework.utils.datetime_utils import utc_now_aware, utc_now_naive

_AUTHORING_SURFACE = "artifacts_settings"


class CustomArtifactDraftNotFoundError(LookupError):
    pass


class CustomArtifactDraftInvalidError(ValueError):
    pass


def _catalog_id(draft_id: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"agentflow:custom-artifact:{draft_id}")


async def finalize_custom_artifact_draft(draft_id: str, *, user_id: str) -> uuid.UUID:
    """Create a catalog row and mark its draft saved in one transaction."""
    async with get_async_session() as session, session.begin():
        draft = await session.scalar(select(ArtifactInstance).where(ArtifactInstance.id == draft_id).with_for_update())
        if draft is None or cast(str, draft.artifact_type) != CUSTOM_ARTIFACT_DRAFT_TYPE:
            raise CustomArtifactDraftNotFoundError

        try:
            state = CustomArtifactDraftState.model_validate(draft.state)
        except ValidationError as exc:
            raise CustomArtifactDraftInvalidError("Artifact draft state is invalid.") from exc

        if state.discarded:
            raise CustomArtifactDraftInvalidError("Discarded artifact drafts cannot be saved.")
        if state.saved:
            if state.saved_artifact_id is None:
                raise CustomArtifactDraftInvalidError("Saved artifact draft is missing its catalog id.")
            saved = await session.get(ArtifactModel, state.saved_artifact_id)
            if saved is None or not cast(bool, saved.is_active):
                raise CustomArtifactDraftInvalidError("Saved artifact draft references a missing catalog row.")
            return state.saved_artifact_id

        conversation = await session.scalar(
            select(Conversation).where(Conversation.id == draft.conversation_id).with_for_update()
        )
        if conversation is None:
            raise CustomArtifactDraftInvalidError("Artifact draft conversation is missing.")

        metadata = conversation.origin_metadata
        if not isinstance(metadata, dict) or metadata.get("surface") != _AUTHORING_SURFACE:
            raise CustomArtifactDraftInvalidError("Artifact draft was not created from Artifacts settings.")

        try:
            context = CustomArtifactAuthoringContext.model_validate(metadata.get(CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY))
            definition = CustomArtifactDefinition.model_validate(draft.content)
        except ValidationError as exc:
            raise CustomArtifactDraftInvalidError("Artifact draft definition is invalid.") from exc

        catalog_id = _catalog_id(draft_id)
        artifact_name = f"custom_artifact_{catalog_id.hex}"
        session.add(
            ArtifactModel(
                id=catalog_id,
                name=artifact_name,
                label=context.label,
                description=context.description,
                body=build_custom_artifact_teaching_prompt(
                    name=artifact_name,
                    label=context.label,
                    description=context.description,
                    render_spec=definition.render_spec,
                    example_content=definition.example_content,
                ),
                icon="ui-card",
                default_status="Draft",
                in_progress_status="",
                actions={},
                requires_review=False,
                review_resolves_on=[],
                supports_streaming=False,
                display_mode="panel",
                render_spec=definition.render_spec.model_dump(mode="json"),
                example_content=definition.example_content,
                created_by_user_id=user_id,
                available=context.available,
                is_active=True,
            )
        )

        now = utc_now_aware()
        draft.state = {
            **state.model_dump(mode="json"),
            "saved": True,
            "saved_at": now.isoformat(),
            "saved_artifact_id": str(catalog_id),
        }
        draft.updated_at = now
        conversation.updated_at = utc_now_naive()
        conversation.replay_version += 1

        marker_now = utc_now_naive()
        await session.execute(
            update(ConversationMarker)
            .where(ConversationMarker.id == review_marker_id(draft.conversation_id, draft.id))
            .values(state="resolved", resolved_at=marker_now, updated_at=marker_now)
        )

        return catalog_id


__all__ = [
    "CustomArtifactDraftInvalidError",
    "CustomArtifactDraftNotFoundError",
    "finalize_custom_artifact_draft",
]
