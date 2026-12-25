"""Exact visible source rows for explicitly reviewed dataset copies."""

import hashlib
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_lab.conversations import is_agent_lab_session_conversation
from agentflow_core.agent_lab.tool_behavior import stored_tool_behavior
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.conversations.access_control_service import ConversationAccessDenied, require_conversation_access
from agentflow_core.database.base import conversation_part_attachment_reference_ids, is_user_visible_part
from agentflow_core.database.migration_models import Conversation, ConversationGrant, ConversationPart
from agentflow_core.evals.tool_behavior import ToolBehavior


class DatasetQuestionSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["lab", "conversation"]
    conversation_id: str = Field(min_length=1, max_length=255)
    part_id: str = Field(min_length=1, max_length=255)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class PreparedDatasetQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str
    scenario_id: str
    tool_behavior: ToolBehavior | None
    attachment_count: int
    source: DatasetQuestionSource

    @property
    def tool_effects_mode(self) -> Literal["live", "isolated"] | None:
        return question_tool_effects_mode(self.tool_behavior)


class DatasetSourceChanged(ValueError):
    pass


def question_tool_effects_mode(behavior: ToolBehavior | None) -> Literal["live", "isolated"] | None:
    """The tool effects mode a question set stores for a source's tool behavior."""
    if behavior is None:
        return None
    if behavior.mode == "recorded":
        raise DatasetSourceChanged(
            "This Lab prompt replays a chat's recorded tool results, which a question set cannot store. "
            "Copy the original chat message instead."
        )
    return behavior.mode


async def read_dataset_question_source(
    session: AsyncSession,
    *,
    kind: Literal["lab", "conversation"],
    conversation_id: str,
    part_id: str,
    user_id: str,
    expected_sha256: str | None = None,
    lock: bool = False,
) -> PreparedDatasetQuestion:
    if lock:
        # A concurrent revoke waits for this copy's transaction, or wins before its access check.
        await session.execute(
            select(ConversationGrant.id)
            .where(
                ConversationGrant.conversation_id == conversation_id,
                ConversationGrant.revoked_at.is_(None),
                or_(ConversationGrant.grantee_id == user_id, ConversationGrant.grantee_type == "tenant"),
            )
            .with_for_update(read=True)
        )
    await require_conversation_access(conversation_id, user_id, session=session)
    conversation: Any = await session.get(Conversation, conversation_id)
    if conversation is None or (kind == "lab" and not is_agent_lab_session_conversation(conversation)):
        raise ConversationAccessDenied()
    query = select(ConversationPart).where(
        ConversationPart.id == part_id, ConversationPart.conversation_id == conversation_id
    )
    if lock:
        query = query.with_for_update(read=True)
    part: Any = await session.scalar(query)
    if part is None or part.replaced_at is not None:
        raise ConversationAccessDenied()
    if kind == "lab":
        if part.part_type != "system_event" or part.extra_metadata.get("agent_lab_event") != "message":
            raise ConversationAccessDenied()
        try:
            behavior = stored_tool_behavior(part.extra_metadata)
        except ValidationError as exc:
            raise DatasetSourceChanged("The saved source tool policy is invalid") from exc
        question_tool_effects_mode(behavior)
        attachment_ids = part.extra_metadata.get("attachments", [])
    else:
        if part.part_type != "user" or not is_user_visible_part(
            part.part_type, parent_call_id=part.parent_call_id, extra_metadata=part.extra_metadata
        ):
            raise ConversationAccessDenied()
        behavior = None
        attachment_ids = conversation_part_attachment_reference_ids(part)
    if not isinstance(part.content, str) or not part.content.strip():
        raise DatasetSourceChanged("The saved prompt is unavailable")
    sha256 = canonical_json_hash(
        {
            "prompt": part.content,
            "tool_behavior": behavior.model_dump(mode="json") if behavior is not None else None,
            "attachments": attachment_ids,
        }
    )
    if expected_sha256 is not None and sha256 != expected_sha256:
        raise DatasetSourceChanged("The source changed. Review the current prompt before copying it.")
    prefix = "lab-row-" if kind == "lab" else "conversation-turn-"
    return PreparedDatasetQuestion(
        prompt=part.content,
        scenario_id=prefix + hashlib.sha256(f"{conversation_id}\0{part_id}".encode()).hexdigest()[:32],
        tool_behavior=behavior,
        attachment_count=len(attachment_ids),
        source=DatasetQuestionSource(kind=kind, conversation_id=conversation_id, part_id=part_id, sha256=sha256),
    )
