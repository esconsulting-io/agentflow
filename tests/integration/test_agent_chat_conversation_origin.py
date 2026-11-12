"""Real-PG contract for the ``agent_chat`` conversation origin type.

A headless agent run (the Contoso recommendations run service is the first
consumer) owns a conversation so its turn, parts and run row persist. Those
conversations must not reach a human inbox: before ``agent_chat`` existed the
runs borrowed ``system_chat``, which the inbox lists by design, so the server
total counted rows the client then had to hide by ``origin_id`` prefix.

This exercises the whole persistence path rather than the in-process
validation set: the row has to survive the ``check_conversation_origin_type``
CHECK constraint (so the migration must be applied), and both the list page
and the count query have to drop it under the inbox origin filter.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from framework.database.connection import close_database
from framework.models.enums import AGENT_CHAT_ORIGIN_TYPE
from framework.services.conversation_service import ConversationService
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
]

# Exactly the filter the SPA inbox sends to ``GET /api/v1/conversations``.
_INBOX_ORIGIN_TYPES = "workflow_chat,system_chat"


@pytest.fixture(autouse=True)
async def _fresh_db_instance(requires_database):
    await close_database()
    yield


@pytest.mark.asyncio
async def test_agent_chat_conversation_persists_and_is_absent_from_the_inbox_page_and_total():
    owner_user_id = canonical_test_user_id(f"auth0|agent-run-origin-{uuid4().hex}")
    workflow = await ConversationService.create_conversation(
        owner_user_id=owner_user_id,
        title="Workflow node chat",
        origin_type="workflow_chat",
    )
    system = await ConversationService.create_conversation(
        owner_user_id=owner_user_id,
        title="Day at a glance",
        origin_type="system_chat",
    )
    agent_chat = await ConversationService.create_conversation(
        owner_user_id=owner_user_id,
        title="Recommendations 2026-09-06",
        origin_type=AGENT_CHAT_ORIGIN_TYPE,
        origin_id=f"recommendations:{owner_user_id}:run_1",
    )

    try:
        stored = await ConversationService.get_conversation(agent_chat.id)
        assert stored is not None
        assert stored.origin_type == AGENT_CHAT_ORIGIN_TYPE

        page = await ConversationService.list_conversations(
            user_id=owner_user_id,
            origin_type=_INBOX_ORIGIN_TYPES,
        )
        total = await ConversationService.count_conversations(
            user_id=owner_user_id,
            origin_type=_INBOX_ORIGIN_TYPES,
        )

        assert {conversation.id for conversation in page} == {workflow.id, system.id}
        assert total == 2
    finally:
        for conversation in (workflow, system, agent_chat):
            await ConversationService.delete_conversation(conversation.id)
