"""Server-captured origin receipts; never copy source, prompts, credentials or answers."""

from typing import cast

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_current_tenant
from framework.database.migration_models import ArtifactInstance, ConversationPart, LLMUsageEvent


async def record_catalog_origin(
    session: AsyncSession,
    *,
    kind: str,
    resource_id: str,
    definition_sha256: str,
    draft: ArtifactInstance | None = None,
) -> None:
    conversation_id = None if draft is None else str(draft.conversation_id)
    draft_id = None if draft is None else str(draft.id)
    source_part_id = source_call_id = model = None
    model_evidence = "unrecorded"
    if draft is not None and draft.created_by_part_id is not None:
        from framework.services.artifact_service import artifact_creator_part_id

        source_reference = cast(str, draft.created_by_part_id)
        matches = [ConversationPart.id == source_reference]
        creator_prefix = artifact_creator_part_id("")
        if source_reference.startswith(creator_prefix):
            # Compare the indexed call_id, rather than concatenating every row in a long conversation.
            matches.append(ConversationPart.call_id == source_reference[len(creator_prefix) :])
        parts = list(
            (
                await session.execute(
                    select(ConversationPart.id, ConversationPart.call_id)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        ConversationPart.part_type == "agent_text",
                        or_(*matches),
                    )
                    .limit(2)
                )
            ).all()
        )
        if len(parts) == 1:
            source_part_id, source_call_id = parts[0]
            if source_call_id is not None:
                models = list(
                    await session.scalars(
                        select(LLMUsageEvent.model_name)
                        .where(
                            LLMUsageEvent.tenant_name == get_current_tenant(),
                            LLMUsageEvent.conversation_id == conversation_id,
                            LLMUsageEvent.call_id == source_call_id,
                            LLMUsageEvent.success.is_(True),
                        )
                        .distinct()
                        .limit(2)
                    )
                )
                if len(models) == 1:
                    model = models[0]
                    model_evidence = "single_source_call_model"
                elif len(models) > 1:
                    model_evidence = "multiple_source_call_models"
    await session.execute(
        text("""
        INSERT INTO catalog_origin_receipts (
            resource_kind, resource_id, surface, conversation_id, draft_artifact_id,
            source_part_id, source_call_id, model_name, model_evidence, definition_sha256
        ) VALUES (:kind, :resource_id, :surface, :conversation_id, :draft_id,
                  :source_part_id, :source_call_id, :model, :model_evidence, :definition_sha256)
    """),
        {
            "kind": kind,
            "resource_id": resource_id,
            "surface": "catalog_api" if draft is None else "chat_draft",
            "conversation_id": conversation_id,
            "draft_id": draft_id,
            "source_part_id": source_part_id,
            "source_call_id": source_call_id,
            "model": model,
            "model_evidence": model_evidence,
            "definition_sha256": definition_sha256,
        },
    )
