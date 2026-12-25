"""Resolve one persisted chat per Teams bot and channel thread."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import TEAMS_THREAD_ORIGIN_TYPE, ConversationData
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Conversation
from agentflow_core.teams.events import TeamsChannelMessage
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def teams_origin_id(message: TeamsChannelMessage) -> str:
    tenant_id, *thread = message.thread_key
    return hashlib.sha256(json.dumps([str(tenant_id), *thread]).encode()).hexdigest()


async def find_teams_conversation(
    message: TeamsChannelMessage, *, session: AsyncSession | None = None
) -> ConversationData | None:
    db = await get_database()
    async with session_scope(db, session) as scoped:
        conversation_id = await scoped.scalar(
            sa.select(Conversation.id).where(
                Conversation.origin_type == TEAMS_THREAD_ORIGIN_TYPE,
                Conversation.origin_id == teams_origin_id(message),
            )
        )
    if conversation_id is None:
        return None
    return await ConversationService.get_conversation(conversation_id)


async def resolve_teams_conversation(
    message: TeamsChannelMessage,
    *,
    owner_user_id: str,
    agent_id: str,
    thread_replies_enabled: bool,
) -> ConversationData | None:
    """Admit only a sender whose membership and account link the caller verified."""
    if not message.mentions_bot and (not thread_replies_enabled or message.activity_id == message.root_message_id):
        return None
    conversation = await find_teams_conversation(message)
    if conversation is None and message.mentions_bot:
        try:
            conversation, _ = await ConversationService.get_or_create_conversation_by_origin(
                owner_user_id=owner_user_id,
                origin_type=TEAMS_THREAD_ORIGIN_TYPE,
                origin_id=teams_origin_id(message),
                title=" ".join(message.text.split())[:120],
                agent_id=agent_id,
            )
        except IntegrityError:
            # Another enrolled member can mention the bot in the same thread concurrently.
            conversation = await find_teams_conversation(message)
            if conversation is None:
                raise
    if conversation is not None and conversation.owner_user_id != owner_user_id:
        await ConversationService.upsert_grant(
            conversation_id=conversation.id,
            grantee_type="user",
            grantee_id=owner_user_id,
            access_level="editor",
            grant_source="teams_thread",
            granted_by_user_id=owner_user_id,
        )
    return conversation
