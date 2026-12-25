"""Lightweight invalidation for a visible conversation, including while idle."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import hashlib
import json

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_recovery import ConversationStreamStore
from agentflow_core.database.conversation_stream_notifications import (
    ConversationStreamWakeCursor,
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.utils.json_types import JsonObject

CHANGE_CHECK_SECONDS = 30.0
CHANGE_COALESCE_SECONDS = 0.1


async def conversation_revision(conversation_id: str) -> str:
    db = await get_database()
    token = await ConversationStreamStore(db).get_conversation_stream_change_token(conversation_id)
    if token is None:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, "Conversation not found")
    # Includes persisted part revisions and run/marker changes, not just max(seq).
    encoded = json.dumps(token, sort_keys=True, default=str, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


async def conversation_change_events(
    conversation_id: str,
    user_id: str,
    *,
    tenant_id: str,
    cursor: ConversationStreamWakeCursor,
    revision: str,
) -> AsyncIterator[JsonObject]:
    """Emit current state on connect and coalesced invalidations thereafter.

    Redis is a hint: a scalar durable check every 30 seconds also recovers a
    missing publish or a disconnected subscriber. No timeline/run presence is
    loaded, and no state is retained for other conversations in the sidebar.
    """
    while True:
        yield {
            "type": "conversation_changed",
            "event_id": revision,
            "content": {"conversation_id": conversation_id, "revision": revision},
        }
        while True:
            try:
                await wait_for_conversation_stream_change(cursor, timeout_seconds=CHANGE_CHECK_SECONDS)
            except asyncio.TimeoutError:
                pass
            else:
                # Collapse bursts of committed parts into one current revision.
                await asyncio.sleep(CHANGE_COALESCE_SECONDS)
            cursor = await capture_conversation_stream_wake_cursor(conversation_id, tenant_id=tenant_id)
            changed_revision = await conversation_revision(conversation_id)
            if changed_revision != revision:
                await require_conversation_access(conversation_id, user_id)
                revision = changed_revision
                break
