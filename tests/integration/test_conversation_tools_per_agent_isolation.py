"""
Integration coverage for per-agent isolation in the conversation tools.

Seeds two conversations for the same user under two distinct agent ids and
verifies that:

  * ``search_past_conversations`` only returns conversations owned by the
    currently-active agent.
  * ``read_conversation`` raises ``ToolError("Conversation not found")``
    when called for another agent's conversation, with the same opaque
    message a missing/foreign-user lookup would produce.

Skipped unless ``DATABASE_URL`` (and ``TENANT``) are set — same gate as the
other integration tests in this folder.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
import uuid

import pytest

from framework.context.tool_context import clear_context
from framework.database.connection import get_database, set_current_tenant
from framework.exceptions import ToolError
from framework.models.agent_models import AgentConfig
from framework.services.conversation_service import ConversationService
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required for per-agent isolation integration test",
    ),
]


_TEST_RUN_ID = uuid.uuid4().hex[:6]
_USER_ID = canonical_test_user_id(f"auth0|isolation_test_{_TEST_RUN_ID}")
_MAIN_AGENT = f"IsolationMainAgent_{_TEST_RUN_ID}"
_SUB_AGENT = f"IsolationSubAgent_{_TEST_RUN_ID}"


def _set_tool_context(agent_id: str) -> None:
    set_full_context_fixture(
        bearer_token=None,
        tenant_id=os.environ["TENANT"],
        user_id=_USER_ID,
        agent_id=agent_id,
    )
    set_current_tenant(os.environ["TENANT"])


def _runtime(agent_id: str) -> ToolRuntimeContext:
    return build_tool_runtime_context(
        call_id=f"isolation-search-{agent_id}",
        conversation_id=f"isolation-current-{_TEST_RUN_ID}",
        user_id=_USER_ID,
        agent_id=agent_id,
    )


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _agent_config(agent_id: str, name: str) -> AgentConfig:
    now = _now_naive()
    return AgentConfig(
        id=agent_id,
        name=name,
        description=f"{name} integration test agent",
        icon="test",
        sub_agent_count=0,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.0},
        created_at=now,
        updated_at=now,
        is_active=True,
    )


@pytest.fixture
async def seeded_two_agent_conversations():
    """Seed two conversations for the same user under different agents."""
    db = await get_database()
    existing_main_agent = await db.get_agent(_MAIN_AGENT)
    existing_sub_agent = await db.get_agent(_SUB_AGENT)
    main_conv_id: str | None = None
    sub_conv_id: str | None = None

    try:
        if existing_main_agent is None:
            await db.create_agent(_agent_config(_MAIN_AGENT, _MAIN_AGENT))
        if existing_sub_agent is None:
            await db.create_agent(_agent_config(_SUB_AGENT, _SUB_AGENT))

        main_conv = await ConversationService.create_conversation(
            owner_user_id=_USER_ID,
            agent_id=_MAIN_AGENT,
            title="Acme renewal planning",
        )
        main_conv_id = main_conv.id
        await ConversationService.add_user_message_part(
            conversation_id=main_conv.id,
            content="When does Acme renewal close?",
            seq=0,
        )

        sub_conv = await ConversationService.create_conversation(
            owner_user_id=_USER_ID,
            agent_id=_SUB_AGENT,
            title="Acme renewal planning",
        )
        sub_conv_id = sub_conv.id
        await ConversationService.add_user_message_part(
            conversation_id=sub_conv.id,
            content="When does Acme renewal close?",
            seq=0,
        )

        yield {"main": main_conv.id, "sub": sub_conv.id}
    finally:
        if main_conv_id:
            await ConversationService.delete_conversation(main_conv_id)
        if sub_conv_id:
            await ConversationService.delete_conversation(sub_conv_id)
        if existing_sub_agent is None:
            await db.delete_agent(_SUB_AGENT)
        if existing_main_agent is None:
            await db.delete_agent(_MAIN_AGENT)


async def test_search_past_conversations_only_returns_own_agents_history(seeded_two_agent_conversations):
    from tools.conversations.search_past_conversations import search_past_conversations

    main_id = seeded_two_agent_conversations["main"]
    sub_id = seeded_two_agent_conversations["sub"]

    # As the main test agent: should only see its own conversation.
    _set_tool_context(_MAIN_AGENT)
    try:
        result = await search_past_conversations("Acme renewal", runtime=_runtime(_MAIN_AGENT))
        assert main_id in result
        assert sub_id not in result
    finally:
        clear_context()

    # As the second test agent: mirror image — only its own conversation.
    _set_tool_context(_SUB_AGENT)
    try:
        result = await search_past_conversations("Acme renewal", runtime=_runtime(_SUB_AGENT))
        assert sub_id in result
        assert main_id not in result
    finally:
        clear_context()


async def test_read_conversation_blocks_other_agents_id(seeded_two_agent_conversations):
    from tools.conversations.read_conversation import read_conversation

    main_id = seeded_two_agent_conversations["main"]
    sub_id = seeded_two_agent_conversations["sub"]

    # The main test agent reading its own conversation: succeeds.
    _set_tool_context(_MAIN_AGENT)
    try:
        own_result = await read_conversation(main_id)
        assert "[seq:" in own_result or own_result == "[end_of_conversation]"

        # The main test agent attempting to read the second agent's conversation: rejected with
        # the same opaque error a missing conversation would produce.
        with pytest.raises(ToolError) as exc_info:
            await read_conversation(sub_id)
        assert "Conversation not found" in str(exc_info.value)
    finally:
        clear_context()

    # And mirror image.
    _set_tool_context(_SUB_AGENT)
    try:
        with pytest.raises(ToolError) as exc_info:
            await read_conversation(main_id)
        assert "Conversation not found" in str(exc_info.value)
    finally:
        clear_context()


async def test_auto_recall_conversations_respects_agent_scope(seeded_two_agent_conversations):
    """Auto-recall must preserve per-agent conversation scoping.

    ``auto_recall_conversations`` wraps the same
    ``ConversationService.search_conversations_for_recall`` the tool uses, so
    a sub-agent's auto-recall can only see conversations it ran — even though
    both agents store conversations under the same user.
    """
    from framework.memory.auto_recall import auto_recall_conversations
    from framework.models.memory_policy import MemoryPolicy

    main_id = seeded_two_agent_conversations["main"]
    sub_id = seeded_two_agent_conversations["sub"]
    policy = MemoryPolicy(conversation_auto_recall=True, conversation_limit=5, min_score=0.0)

    main_matches = await auto_recall_conversations(
        memory_policy=policy,
        user_id=_USER_ID,
        agent_id=_MAIN_AGENT,
        query="Acme renewal",
    )
    main_ids = {match.conversation.id for match in (main_matches or [])}
    assert main_id in main_ids
    assert sub_id not in main_ids

    sub_matches = await auto_recall_conversations(
        memory_policy=policy,
        user_id=_USER_ID,
        agent_id=_SUB_AGENT,
        query="Acme renewal",
    )
    sub_ids = {match.conversation.id for match in (sub_matches or [])}
    assert sub_id in sub_ids
    assert main_id not in sub_ids
