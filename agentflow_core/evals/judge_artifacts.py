"""Turn-specific published artifact evidence for evaluation and replay."""

from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.database.migration_models import ConversationPart
from agentflow_core.evals.judge_input import artifact_evidence


async def save_turn_artifacts(
    conversation_id: str, message_id: str, turn: int, *, session: AsyncSession | None = None
) -> None:
    """Keep published versions before the next eval turn can overwrite them."""
    artifacts = artifact_evidence(await ArtifactService.get_artifacts_by_conversation(conversation_id))
    if not artifacts:
        return
    snapshot = {"eval_artifacts": [dict(item, turn=turn) for item in artifacts]}
    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            update(ConversationPart)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.id == message_id,
                ConversationPart.part_type == "user",
            )
            .values(extra_metadata=ConversationPart.extra_metadata.concat(snapshot))
            .returning(ConversationPart.id)
        )
        result.scalar_one()


async def earlier_artifacts(
    conversation_id: str, message_ids: list[str], *, session: AsyncSession | None = None
) -> list[dict[str, Any]]:
    async with tenant_session_scope(session) as scoped:
        snapshots = await scoped.scalars(
            select(ConversationPart.extra_metadata["eval_artifacts"])
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.id.in_(message_ids),
                ConversationPart.part_type == "user",
                ConversationPart.extra_metadata.has_key("eval_artifacts"),
            )
            .order_by(ConversationPart.seq)
        )
        return [artifact for snapshot in snapshots for artifact in snapshot]
