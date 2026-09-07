"""Atomic finalization for Settings-authored MDX custom artifacts."""

from __future__ import annotations

import json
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
    enum_bound_data_keys,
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


def build_custom_artifact_mdx_teaching_prompt(
    *,
    name: str,
    label: str,
    description: str,
    mdx_source: str,
    example_data: dict,
) -> str:
    """Teach the LLM to emit runtime data while the catalog owns presentation."""
    example_json = json.dumps(example_data, indent=2, ensure_ascii=False)
    constrained = enum_bound_data_keys(mdx_source)
    constraints = ""
    if constrained:
        allowed = "\n".join(
            f"- `{key}` must be exactly one of: {', '.join(values)}" for key, values in sorted(constrained.items())
        )
        constraints = (
            "\nThese keys drive how the renderer presents the artifact and accept only a fixed set of values:\n\n"
            f"{allowed}\n\n"
            "Choose each of them to match the meaning of the value it accompanies in the data you are emitting.\n"
            "Never copy the example's choice when your content means something else.\n"
        )
    return f"""# {label}

{description}

Use this artifact when the user needs the finished result described above. The catalog owns the A2MDX renderer.
Emit exactly one `<{name}>` artifact whose body contains runtime data only, using exactly the same keys and JSON
value types as this example:

```json
{example_json}
```
{constraints}
Do not emit `mdx`, `source`, `catalog_id`, or `example_data` wrapper fields. Do not add, omit, or rename keys. Use
only information supported by the conversation and available context. If a required value is unavailable, do not
emit the artifact; explain what is missing instead of inventing a value.
"""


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

        if state.saved:
            if state.saved_artifact_id is None:
                raise CustomArtifactDraftInvalidError("Saved artifact draft is missing its catalog id.")
            saved = await session.get(ArtifactModel, state.saved_artifact_id)
            if saved is None:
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

        catalog_id = uuid.uuid4()
        artifact_name = f"custom_artifact_{catalog_id.hex}"
        body = build_custom_artifact_mdx_teaching_prompt(
            name=artifact_name,
            label=context.label,
            description=context.description,
            mdx_source=definition.mdx.source,
            example_data=dict(definition.example_data),
        )
        render_spec = None
        example_content = None
        mdx_source = definition.mdx.source
        example_data = dict(definition.example_data)
        session.add(
            ArtifactModel(
                id=catalog_id,
                name=artifact_name,
                label=context.label,
                description=context.description,
                body=body,
                icon="ui-card",
                default_status="Draft",
                in_progress_status="",
                actions={},
                requires_review=False,
                review_resolves_on=[],
                supports_streaming=False,
                display_mode="panel",
                render_spec=render_spec,
                example_content=example_content,
                mdx_source=mdx_source,
                example_data=example_data,
                created_by_user_id=user_id,
                available=True,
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
    "build_custom_artifact_mdx_teaching_prompt",
    "finalize_custom_artifact_draft",
]
