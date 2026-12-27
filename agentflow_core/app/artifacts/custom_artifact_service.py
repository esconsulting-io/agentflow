"""Atomic finalization for Settings-authored MDX custom artifacts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast
import uuid

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.artifacts.artifact_review_markers import review_marker_id
from agentflow_core.artifacts.assets import validate_a2mdx_assets
from agentflow_core.artifacts.custom_artifact_prompt import build_custom_artifact_mdx_teaching_prompt
from agentflow_core.artifacts.custom_renderer import (
    CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY,
    CUSTOM_ARTIFACT_DRAFT_TYPE,
    CustomArtifactAuthoringContext,
    CustomArtifactDefinition,
    CustomArtifactDraftState,
    a2mdx_asset_references,
)
from agentflow_core.artifacts.specs import ArtifactContentValidationError
from agentflow_core.audit.catalog_audit_service import record_catalog_mutation
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.catalog_ownership import require_catalog_writes_available
from agentflow_core.database.agent_assignment_store import lock_active_agents_in_session
from agentflow_core.database.connection import get_current_tenant, get_database, tenant_write_scope
from agentflow_core.database.migration_models import ArtifactInstance, ArtifactModel, Conversation, ConversationMarker
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.plugins.catalog_scope import catalog_owner_path
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.scoping.resource_binding_writes import upsert_scoped_resource_binding_in_session
from agentflow_core.utils.datetime_utils import utc_now_aware

_AUTHORING_SURFACE = "artifacts_settings"


class CustomArtifactDraftNotFoundError(LookupError):
    pass


class CustomArtifactDraftInvalidError(ValueError):
    pass


class CustomArtifactDraftAuthoringDetailsError(CustomArtifactDraftInvalidError):
    def __init__(self, context: object) -> None:
        super().__init__("Review the artifact name and description before saving.")
        details = context if isinstance(context, dict) else {}
        self.authoring_context = {
            field: details[field] if isinstance(details.get(field), str) else None for field in ("label", "description")
        }


async def _lock_draft(session: AsyncSession, draft_id: str) -> tuple[ArtifactInstance, CustomArtifactDraftState]:
    draft = await session.scalar(select(ArtifactInstance).where(ArtifactInstance.id == draft_id).with_for_update())
    if draft is None or cast(str, draft.artifact_type) != CUSTOM_ARTIFACT_DRAFT_TYPE:
        raise CustomArtifactDraftNotFoundError
    try:
        state = CustomArtifactDraftState.model_validate(draft.state)
    except ValidationError as exc:
        raise CustomArtifactDraftInvalidError("Artifact draft state is invalid.") from exc
    return draft, state


async def _already_saved_catalog_id(session: AsyncSession, state: CustomArtifactDraftState) -> uuid.UUID:
    if state.saved_artifact_id is None:
        raise CustomArtifactDraftInvalidError("Saved artifact draft is missing its catalog id.")
    saved = await session.get(ArtifactModel, state.saved_artifact_id)
    if saved is None:
        raise CustomArtifactDraftInvalidError("Saved artifact draft references a missing catalog row.")
    return state.saved_artifact_id


async def _lock_authoring_conversation(
    session: AsyncSession, draft: ArtifactInstance, creation_scope_path: tuple[ScopeRef, ...]
) -> tuple[Conversation, dict]:
    """Lock the draft's conversation and require it to be an Artifacts-settings draft in the selected scope."""
    conversation = await session.scalar(
        select(Conversation).where(Conversation.id == draft.conversation_id).with_for_update()
    )
    if conversation is None:
        raise CustomArtifactDraftInvalidError("Artifact draft conversation is missing.")

    authoring_partition = cast(str | None, conversation.scope_partition_key)
    if authoring_partition is not None:
        tenant = get_current_tenant()
        if tenant is None or not creation_scope_path:
            raise CustomArtifactDraftInvalidError("Select the artifact draft's authoring scope before saving.")
        selected_partition = canonical_scope_partition(
            tenant,
            [
                {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id}
                for ref in creation_scope_path
            ],
        )
        if authoring_partition != selected_partition:
            raise CustomArtifactDraftInvalidError("Artifact draft must be saved in its authoring scope.")

    metadata = conversation.origin_metadata
    if not isinstance(metadata, dict) or metadata.get("surface") != _AUTHORING_SURFACE:
        raise CustomArtifactDraftInvalidError("Artifact draft was not created from Artifacts settings.")
    return conversation, metadata


async def _validated_draft_inputs(
    session: AsyncSession,
    draft: ArtifactInstance,
    metadata: dict,
    authoring_context: CustomArtifactAuthoringContext | None,
) -> tuple[CustomArtifactAuthoringContext, CustomArtifactDefinition]:
    context_value = (
        authoring_context.model_dump(mode="json")
        if authoring_context is not None
        else metadata.get(CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY)
    )
    try:
        context = CustomArtifactAuthoringContext.model_validate(context_value)
    except ValidationError as exc:
        raise CustomArtifactDraftAuthoringDetailsError(context_value) from exc
    try:
        definition = CustomArtifactDefinition.model_validate(draft.content)
    except ValidationError as exc:
        raise CustomArtifactDraftInvalidError("Artifact draft definition is invalid.") from exc

    try:
        await validate_a2mdx_assets(
            session,
            a2mdx_asset_references(definition.mdx.source, dict(definition.example_data)),
            artifact_type=CUSTOM_ARTIFACT_DRAFT_TYPE,
            conversation_id=None,
            path_prefix="example_data",
        )
    except ArtifactContentValidationError as exc:
        raise CustomArtifactDraftInvalidError(exc.feedback) from exc
    return context, definition


def _new_catalog_artifact(
    *,
    catalog_id: uuid.UUID,
    artifact_name: str,
    context: CustomArtifactAuthoringContext,
    definition: CustomArtifactDefinition,
    body: str,
    user_id: str,
    catalog_scope_path: Sequence[ScopeRef],
) -> ArtifactModel:
    return ArtifactModel(
        id=catalog_id,
        name=artifact_name,
        label=context.label,
        description=context.description,
        body=body,
        icon="ui-card",
        default_status="Ready",
        in_progress_status="Composing",
        actions={},
        requires_review=False,
        review_resolves_on=[],
        supports_streaming=False,
        display_mode="panel",
        mdx_source=definition.mdx.source,
        example_data=dict(definition.example_data),
        created_by_user_id=user_id,
        owner_scope=catalog_scope_path[-1].model_dump() if catalog_scope_path else None,
        available=True,
    )


async def _bind_to_creation_scope(
    session: AsyncSession, catalog_scope_path: Sequence[ScopeRef], catalog_id: uuid.UUID
) -> None:
    """Enable the new type at the creating scope only; a deeper creation disables it at the root."""
    root, leaf = catalog_scope_path[0], catalog_scope_path[-1]
    creation = {
        "scoped_creation": True,
        "scoped_creation_scope_type": leaf.scope_type,
        "scoped_creation_scope_id": leaf.scope_id,
    }
    if root != leaf:
        await upsert_scoped_resource_binding_in_session(
            session,
            provider=root.provider,
            scope_type=root.scope_type,
            scope_id=root.scope_id,
            resource_type="artifact_type",
            resource_id=str(catalog_id),
            binding_action="remove",
            binding_document={**creation, "enabled": False},
        )
    await upsert_scoped_resource_binding_in_session(
        session,
        provider=leaf.provider,
        scope_type=leaf.scope_type,
        scope_id=leaf.scope_id,
        resource_type="artifact_type",
        resource_id=str(catalog_id),
        binding_action="add",
        binding_document={**creation, "enabled": True},
    )


async def finalize_custom_artifact_draft(
    draft_id: str,
    *,
    user_id: str,
    principal: AuthenticatedPrincipal | None = None,
    authoring_context: CustomArtifactAuthoringContext | None = None,
    creation_scope_path: tuple[ScopeRef, ...] = (),
    agent_ids: Sequence[str] = (),
    session: AsyncSession | None = None,
) -> uuid.UUID:
    """Create a catalog row, assign it to ``agent_ids``, and mark its draft saved in one transaction.

    An already-saved draft returns its catalog id unchanged; ``agent_ids`` apply to the first save only. A caller
    that passes ``session`` runs all of it in its own open transaction and owns the commit.
    """
    if principal is not None and principal.user_id != user_id:
        raise ValueError("Artifact author principal does not match the creator")
    async with tenant_write_scope(session) as write_session:
        draft, state = await _lock_draft(write_session, draft_id)
        if state.discarded:
            raise CustomArtifactDraftInvalidError("This artifact draft was discarded.")
        if state.saved:
            return await _already_saved_catalog_id(write_session, state)
        conversation, metadata = await _lock_authoring_conversation(write_session, draft, creation_scope_path)
        context, definition = await _validated_draft_inputs(write_session, draft, metadata, authoring_context)

        # The full selection above verifies the draft partition; only the owner path decides catalog ownership.
        catalog_scope_path = catalog_owner_path(creation_scope_path)
        if catalog_scope_path:
            await require_catalog_writes_available(write_session)
        catalog_id = uuid.uuid4()
        artifact_name = f"custom_artifact_{catalog_id.hex}"
        body = build_custom_artifact_mdx_teaching_prompt(
            name=artifact_name,
            label=context.label,
            description=context.description,
            example_data=dict(definition.example_data),
            mdx_source=definition.mdx.source,
        )
        write_session.add(
            _new_catalog_artifact(
                catalog_id=catalog_id,
                artifact_name=artifact_name,
                context=context,
                definition=definition,
                body=body,
                user_id=user_id,
                catalog_scope_path=catalog_scope_path,
            )
        )
        if catalog_scope_path:
            await _bind_to_creation_scope(write_session, catalog_scope_path, catalog_id)

        if agent_ids:
            await write_session.flush()
            db = await get_database()
            await lock_active_agents_in_session(write_session, agent_ids)
            for agent_id in agent_ids:
                await AgentCatalogStore(db).assign_artifact(agent_id, str(catalog_id), session=write_session)

        now = utc_now_aware()
        draft.state = {
            **state.model_dump(mode="json"),
            "saved": True,
            "saved_at": now.isoformat(),
            "saved_artifact_id": str(catalog_id),
        }
        draft.updated_at = now
        if authoring_context is not None:
            conversation.origin_metadata = {
                **metadata,
                CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY: context.model_dump(mode="json"),
            }
        conversation.updated_at = utc_now_aware()
        conversation.replay_version += 1

        marker_now = utc_now_aware()
        await write_session.execute(
            update(ConversationMarker)
            .where(ConversationMarker.id == review_marker_id(draft.conversation_id, draft.id))
            .values(state="resolved", resolved_at=marker_now, updated_at=marker_now)
        )

        if principal is not None:
            await record_catalog_mutation(
                write_session,
                principal,
                action="artifact_type.create",
                kind="artifact_type",
                resource_id=str(catalog_id),
                before=None,
                after={
                    "name": artifact_name,
                    "label": context.label,
                    "description": context.description,
                    "body": body,
                    "mdx_source": definition.mdx.source,
                    "example_data": dict(definition.example_data),
                    "agent_ids": list(agent_ids),
                    "available": True,
                },
                origin_draft=draft,
            )
        return catalog_id


__all__ = [
    "CustomArtifactDraftAuthoringDetailsError",
    "CustomArtifactDraftInvalidError",
    "CustomArtifactDraftNotFoundError",
    "finalize_custom_artifact_draft",
]
