"""Agent Lab conversation writes within the caller's transaction."""

from __future__ import annotations

from datetime import datetime
import json
from typing import Any, cast

from sqlalchemy import select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.base import AGENT_LAB_ORIGIN_TYPE, CONVERSATION_OWNER_GRANT_SOURCE
from agentflow_core.database.conversation_grant_store import conversation_grant_id
from agentflow_core.database.migration_models import Conversation, ConversationGrant, ConversationPart
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.json_types import JsonObject


async def update_agent_lab_auto_if_current(
    scoped: AsyncSession,
    conversation_id: str,
    expected_auto: JsonObject,
    next_auto: JsonObject,
) -> bool:
    """Replace the auto state only if no concurrent request changed it."""
    result = await scoped.execute(
        text(
            """
            UPDATE conversations
               SET extra_metadata = jsonb_set(
                     COALESCE(extra_metadata::jsonb, '{}'::jsonb),
                     '{agent_lab,auto}',
                     CAST(:next_auto AS jsonb),
                     true
                   ),
                   updated_at = :updated_at
             WHERE id = :conversation_id
               AND COALESCE(
                     NULLIF(extra_metadata::jsonb -> 'agent_lab' -> 'auto', '{}'::jsonb),
                     '{"mode":"manual","proposals":[]}'::jsonb
                   )
                   = CAST(:expected_auto AS jsonb)
            """
        ),
        {
            "conversation_id": conversation_id,
            "expected_auto": json.dumps(expected_auto),
            "next_auto": json.dumps(next_auto),
            "updated_at": utc_now_aware(),
        },
    )
    return (cast(CursorResult[Any], result).rowcount or 0) > 0  # stubs: DML is Result


async def save_recommendation_approval(
    scoped: AsyncSession,
    *,
    session_id: str,
    owner_user_id: str,
    agent_id: str,
    child_id: str,
    child_title: str,
    child_origin_id: str,
    child_metadata: JsonObject,
    session_metadata: JsonObject,
    expected_agent_lab_metadata: JsonObject,
    message_id: str,
    message_responses: list[JsonObject],
    now: datetime,
) -> bool:
    """Lock the parent and response, then reuse or create the candidate and record the approval."""
    parent_result = await scoped.execute(select(Conversation).where(Conversation.id == session_id).with_for_update())
    parent = parent_result.scalar_one_or_none()
    if parent is None:
        return False
    if cast(str | None, parent.owner_user_id) != owner_user_id:
        raise ValueError("Lab approval must preserve its parent owner")
    parent_metadata = dict(parent.extra_metadata)
    agent_lab_metadata = parent_metadata.get(AGENT_LAB_ORIGIN_TYPE)
    if agent_lab_metadata != expected_agent_lab_metadata:
        return False

    message_result = await scoped.execute(
        select(ConversationPart).where(ConversationPart.id == message_id).with_for_update()
    )
    message_part = message_result.scalar_one_or_none()
    if message_part is None or cast(str, message_part.conversation_id) != session_id:
        raise ValueError("The seeded Agent Lab message is unavailable")

    scope_clause = (
        Conversation.scope_partition_key.is_(None)
        if parent.scope_partition_key is None
        else Conversation.scope_partition_key == parent.scope_partition_key
    )
    child_result = await scoped.execute(
        select(Conversation)
        .where(
            Conversation.owner_user_id == owner_user_id,
            Conversation.origin_type == AGENT_LAB_ORIGIN_TYPE,
            Conversation.origin_id == child_origin_id,
            scope_clause,
        )
        .limit(1)
    )
    child = child_result.scalar_one_or_none()
    if child is None:
        child = Conversation(
            id=child_id,
            owner_user_id=owner_user_id,
            title=child_title,
            agent_id=agent_id,
            extra_metadata=child_metadata,
            origin_type=AGENT_LAB_ORIGIN_TYPE,
            origin_id=child_origin_id,
            scope_partition_key=parent.scope_partition_key,
            creation_scope=parent.creation_scope,
            created_at=now,
            updated_at=now,
        )
        scoped.add(child)
        scoped.add(
            ConversationGrant(
                id=conversation_grant_id(child.id, "user", owner_user_id),
                conversation_id=child.id,
                grantee_type="user",
                grantee_id=owner_user_id,
                access_level="owner",
                grant_source=CONVERSATION_OWNER_GRANT_SOURCE,
                granted_by_user_id=owner_user_id,
                created_at=now,
                updated_at=now,
            )
        )
    elif (
        cast(str, child.id) != child_id
        or cast(str, child.agent_id) != agent_id
        or cast(str, child.owner_user_id) != owner_user_id
    ):
        raise ValueError("Agent Lab approval origin belongs to a different candidate conversation")

    next_agent_lab_metadata = session_metadata.get(AGENT_LAB_ORIGIN_TYPE)
    if not isinstance(next_agent_lab_metadata, dict):
        raise ValueError("Agent Lab approval metadata is unavailable")
    parent_metadata[AGENT_LAB_ORIGIN_TYPE] = next_agent_lab_metadata
    parent.extra_metadata = parent_metadata
    parent.updated_at = now
    message_metadata = dict(message_part.extra_metadata)
    message_metadata["responses"] = message_responses
    message_part.extra_metadata = message_metadata
    message_part.completed_at = now
    return True


def grant_lane_editor(scoped: AsyncSession, child_id: str, actor: str, now: datetime) -> None:
    scoped.add(
        ConversationGrant(
            id=conversation_grant_id(child_id, "user", actor),
            conversation_id=child_id,
            grantee_type="user",
            grantee_id=actor,
            access_level="editor",
            grant_source="agent_lab_approval",
            granted_by_user_id=actor,
            created_at=now,
            updated_at=now,
        )
    )
