"""
Integration coverage for per-agent isolation in the conversation tools.

Seeds two conversations for the same user — one with ``agent_id=MainAgent``,
one with ``agent_id=SubAgentX`` — and verifies that:

  * ``search_past_conversations`` only returns conversations owned by the
    currently-active agent (as determined by ``set_full_context``).
  * ``read_conversation`` raises ``ToolError("Conversation not found")``
    when called for another agent's conversation, with the same opaque
    message a missing/foreign-user lookup would produce.

Skipped unless ``DATABASE_URL`` (and ``TENANT``) are set — same gate as the
other integration tests in this folder.
"""

from __future__ import annotations

import os
import uuid

import pytest

from framework.context.tool_context import clear_context, set_full_context
from framework.exceptions import ToolError
from framework.services.conversation_service import ConversationService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required for per-agent isolation integration test",
    ),
]


_USER_ID = f"auth0|isolation_test_{uuid.uuid4().hex[:6]}"
_MAIN_AGENT = "MainAgent"
_SUB_AGENT = "SubAgentX"


@pytest.fixture
async def seeded_two_agent_conversations():
    """Seed two conversations for the same user under different agents."""
    main_conv_id = f"conv_iso_main_{uuid.uuid4().hex[:6]}"
    sub_conv_id = f"conv_iso_sub_{uuid.uuid4().hex[:6]}"

    await ConversationService.create_conversation(
        conversation_id=main_conv_id,
        user_id=_USER_ID,
        agent_id=_MAIN_AGENT,
        title="Acme renewal planning",
    )
    await ConversationService.add_user_message_part(
        conversation_id=main_conv_id,
        content="When does Acme renewal close?",
    )

    await ConversationService.create_conversation(
        conversation_id=sub_conv_id,
        user_id=_USER_ID,
        agent_id=_SUB_AGENT,
        title="Acme renewal planning",
    )
    await ConversationService.add_user_message_part(
        conversation_id=sub_conv_id,
        content="When does Acme renewal close?",
    )

    yield {"main": main_conv_id, "sub": sub_conv_id}

    await ConversationService.delete_conversation(main_conv_id)
    await ConversationService.delete_conversation(sub_conv_id)


async def test_search_past_conversations_only_returns_own_agents_history(seeded_two_agent_conversations):
    from tools.conversations.search_past_conversations import search_past_conversations

    main_id = seeded_two_agent_conversations["main"]
    sub_id = seeded_two_agent_conversations["sub"]

    # As MainAgent: should only see the MainAgent conversation.
    set_full_context(bearer_token=None, tenant_id=os.environ["TENANT"], user_id=_USER_ID, agent_id=_MAIN_AGENT)
    try:
        result = await search_past_conversations("Acme renewal")
        assert main_id in result
        assert sub_id not in result
    finally:
        clear_context()

    # As SubAgentX: mirror image — only the SubAgentX conversation.
    set_full_context(bearer_token=None, tenant_id=os.environ["TENANT"], user_id=_USER_ID, agent_id=_SUB_AGENT)
    try:
        result = await search_past_conversations("Acme renewal")
        assert sub_id in result
        assert main_id not in result
    finally:
        clear_context()


async def test_read_conversation_blocks_other_agents_id(seeded_two_agent_conversations):
    from tools.conversations.read_conversation import read_conversation

    main_id = seeded_two_agent_conversations["main"]
    sub_id = seeded_two_agent_conversations["sub"]

    # MainAgent reading its own conversation: succeeds.
    set_full_context(bearer_token=None, tenant_id=os.environ["TENANT"], user_id=_USER_ID, agent_id=_MAIN_AGENT)
    try:
        own_result = await read_conversation(main_id)
        assert "[seq:" in own_result or own_result == "[end_of_conversation]"

        # MainAgent attempting to read SubAgentX's conversation: rejected with
        # the same opaque error a missing conversation would produce.
        with pytest.raises(ToolError) as exc_info:
            await read_conversation(sub_id)
        assert "Conversation not found" in str(exc_info.value)
    finally:
        clear_context()

    # And mirror image.
    set_full_context(bearer_token=None, tenant_id=os.environ["TENANT"], user_id=_USER_ID, agent_id=_SUB_AGENT)
    try:
        with pytest.raises(ToolError) as exc_info:
            await read_conversation(main_id)
        assert "Conversation not found" in str(exc_info.value)
    finally:
        clear_context()


async def test_recall_conversations_for_memory_policy_respects_agent_scope(seeded_two_agent_conversations):
    """Stage 4 auto-recall must inherit Stage 2's per-agent scoping invariant.

    The Stage 4 ``recall_conversations_for_memory_policy`` wraps the same
    ``ConversationService.search_conversations_for_recall`` the tool uses, so
    a sub-agent's auto-recall can only see conversations it ran — even though
    both agents store conversations under the same user.
    """
    from app.endpoints.shared import MemoryPolicy, recall_conversations_for_memory_policy

    main_id = seeded_two_agent_conversations["main"]
    sub_id = seeded_two_agent_conversations["sub"]
    policy = MemoryPolicy(conversation_auto_recall=True, conversation_limit=5, min_score=0.0)

    main_matches = await recall_conversations_for_memory_policy(
        memory_policy=policy,
        user_id=_USER_ID,
        agent_id=_MAIN_AGENT,
        query="Acme renewal",
    )
    main_ids = {match.conversation.id for match in (main_matches or [])}
    assert main_id in main_ids
    assert sub_id not in main_ids

    sub_matches = await recall_conversations_for_memory_policy(
        memory_policy=policy,
        user_id=_USER_ID,
        agent_id=_SUB_AGENT,
        query="Acme renewal",
    )
    sub_ids = {match.conversation.id for match in (sub_matches or [])}
    assert sub_id in sub_ids
    assert main_id not in sub_ids
