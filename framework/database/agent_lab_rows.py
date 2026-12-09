"""Agent Lab session rows, read and written for the Agent Lab endpoints.

Each function runs inside the caller's session, so the endpoint keeps its transactions.
"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.base import JsonObjectBag
from framework.database.migration_models import Agent, Conversation, ConversationPart


async def list_lab_created_agents(session: AsyncSession, lab_session_id: str) -> list[Agent]:
    """Active agents promoted from one Agent Lab session, newest first."""
    return list(
        (
            await session.execute(
                select(Agent)
                .where(
                    Agent.extra_metadata["agent_lab_origin"]["session_id"].as_string() == lab_session_id,
                    Agent.is_active.is_(True),
                )
                .order_by(Agent.created_at.desc())
            )
        )
        .scalars()
        .all()
    )


async def read_lab_message_part(
    session: AsyncSession, message_id: str, conversation_id: str
) -> ConversationPart | None:
    """The conversation part with this id in the Lab conversation, or None."""
    return await session.scalar(
        select(ConversationPart).where(
            ConversationPart.id == message_id,
            ConversationPart.conversation_id == conversation_id,
        )
    )


async def replace_conversation_metadata(
    session: AsyncSession, conversation_id: str, extra_metadata: JsonObjectBag
) -> Conversation | None:
    """Overwrite a conversation's metadata and return the refreshed row, or None when it does not exist."""
    return await session.scalar(
        update(Conversation)
        .where(Conversation.id == conversation_id)
        .values(extra_metadata=extra_metadata)
        .returning(Conversation)
        .execution_options(populate_existing=True)
    )
