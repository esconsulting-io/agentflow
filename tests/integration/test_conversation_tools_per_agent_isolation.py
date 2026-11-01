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
import re
from types import SimpleNamespace
import uuid

import pytest

from framework.context.tool_context import clear_context
from framework.database.base import ConversationPartData
from framework.database.connection import get_database, set_current_tenant
from framework.exceptions import ToolError
from framework.models.agent_models import AgentConfig
from framework.models.enums import SYSTEM_CHAT_ORIGIN_TYPE
from framework.models.executable import EventType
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
_FOREIGN_USER_ID = canonical_test_user_id(f"auth0|isolation_foreign_{_TEST_RUN_ID}")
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
        tenant_id=os.environ["TENANT"],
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
    foreign_conv_id: str | None = None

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

        foreign_conv = await ConversationService.create_conversation(
            owner_user_id=_FOREIGN_USER_ID,
            agent_id=_MAIN_AGENT,
            title="Foreign Acme renewal planning",
        )
        foreign_conv_id = foreign_conv.id
        await ConversationService.add_user_message_part(
            conversation_id=foreign_conv.id,
            content="Foreign tenant-user renewal secret",
            seq=0,
        )

        yield {"main": main_conv.id, "sub": sub_conv.id, "foreign": foreign_conv.id}
    finally:
        if main_conv_id:
            await ConversationService.delete_conversation(main_conv_id)
        if sub_conv_id:
            await ConversationService.delete_conversation(sub_conv_id)
        if foreign_conv_id:
            await ConversationService.delete_conversation(foreign_conv_id)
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


async def test_search_current_conversation_returns_only_the_runtime_conversation(seeded_two_agent_conversations):
    from tools.conversations.search_current_conversation import search_current_conversation

    main_id = seeded_two_agent_conversations["main"]
    sub_id = seeded_two_agent_conversations["sub"]
    _set_tool_context(_MAIN_AGENT)
    try:
        result = await search_current_conversation(
            "Acme renewal",
            runtime=build_tool_runtime_context(
                call_id="current-search",
                conversation_id=main_id,
                user_id=_USER_ID,
                agent_id=_MAIN_AGENT,
            ),
        )
        assert main_id in result
        assert sub_id not in result
        assert "When does Acme renewal close?" in result
    finally:
        clear_context()


async def test_search_current_conversation_returns_separated_matching_turns(seeded_two_agent_conversations):
    from tools.conversations.search_current_conversation import search_current_conversation

    main_id = seeded_two_agent_conversations["main"]
    await ConversationService.add_user_message_part(
        conversation_id=main_id,
        content="Nebula renewal first decision.",
        seq=100,
    )
    await ConversationService.add_user_message_part(
        conversation_id=main_id,
        content="Nebula renewal second decision.",
        seq=200,
    )

    _set_tool_context(_MAIN_AGENT)
    try:
        result = await search_current_conversation(
            "Nebula renewal",
            runtime=build_tool_runtime_context(
                call_id="current-search-separated",
                conversation_id=main_id,
                user_id=_USER_ID,
                agent_id=_MAIN_AGENT,
            ),
        )
        assert "Nebula renewal first decision." in result
        assert "Nebula renewal second decision." in result
    finally:
        clear_context()


async def test_search_current_conversation_finds_persisted_tool_and_sub_agent_results(
    seeded_two_agent_conversations,
):
    from tools.conversations.search_current_conversation import search_current_conversation

    main_id = seeded_two_agent_conversations["main"]
    db = await get_database()
    now = _now_naive()
    await db.create_conversation_part(
        ConversationPartData(
            id=f"tool_result_{_TEST_RUN_ID}",
            conversation_id=main_id,
            part_type="tool_response",
            seq=10,
            parent_call_id="root_call_1",
            root_call_id="root_call_1",
            call_id="tool_call_1",
            tool_name="renewal_lookup",
            output_data={"contract_marker": "zephyr-tool-result"},
            status="completed",
            started_at=now,
        )
    )
    await db.create_conversation_part(
        ConversationPartData(
            id=f"sub_result_{_TEST_RUN_ID}",
            conversation_id=main_id,
            part_type="sub_agent_response",
            seq=11,
            parent_call_id="sub_agent_call_1",
            root_call_id="root_call_1",
            call_id="sub_tool_call_1",
            tool_name="ResearchAgent",
            output_data={"finding": "quasar-sub-agent-result"},
            status="completed",
            started_at=now,
        )
    )

    _set_tool_context(_MAIN_AGENT)
    try:
        main_result = await search_current_conversation(
            "zephyr tool result",
            runtime=build_tool_runtime_context(
                call_id="main-tool-result-search",
                parent_call_id="root_call_2",
                root_call_id="root_call_2",
                conversation_id=main_id,
                user_id=_USER_ID,
                agent_id=_MAIN_AGENT,
            ),
        )
        assert "zephyr-tool-result" in main_result
    finally:
        clear_context()

    _set_tool_context(_SUB_AGENT)
    try:
        sub_result = await search_current_conversation(
            "quasar sub agent result",
            runtime=build_tool_runtime_context(
                call_id="sub-result-search",
                parent_call_id="sub_agent_call_1",
                root_call_id="root_call_1",
                conversation_id=main_id,
                user_id=_USER_ID,
                agent_id=_SUB_AGENT,
            ),
        )
        assert "quasar-sub-agent-result" in sub_result
        assert "zephyr-tool-result" not in sub_result
    finally:
        clear_context()


async def test_search_current_conversation_cannot_read_another_users_conversation_id(
    seeded_two_agent_conversations,
):
    from tools.conversations.search_current_conversation import search_current_conversation

    _set_tool_context(_MAIN_AGENT)
    try:
        result = await search_current_conversation(
            "renewal secret",
            runtime=build_tool_runtime_context(
                call_id="foreign-current-search",
                conversation_id=seeded_two_agent_conversations["foreign"],
                user_id=_USER_ID,
                agent_id=_MAIN_AGENT,
            ),
        )
        assert result == "No relevant context found in the current conversation."
        assert "Foreign tenant-user renewal secret" not in result
    finally:
        clear_context()


async def test_search_current_conversation_recovers_a_turn_removed_from_live_history_by_compaction(
    seeded_two_agent_conversations,
):
    from framework.agents.conversation_memory import ConversationMemoryManager, MemoryConfig
    from framework.agents.history_rebuilder import rebuild
    from tools.conversations.search_current_conversation import search_current_conversation

    class _SummaryLLM:
        async def create_chat_completion(self, **_kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Summary of earlier planning."))]
            )

    main_id = seeded_two_agent_conversations["main"]
    _set_tool_context(_MAIN_AGENT)
    try:
        for seq, flag in enumerate(("ui_hidden", "hidden", "injected"), start=1):
            await ConversationService.add_user_message_part(
                conversation_id=main_id,
                content=f"Private adjacent record for {flag}",
                seq=seq,
                extra_metadata={flag: True},
            )
        for seq in range(4, 10):
            await ConversationService.add_user_message_part(
                conversation_id=main_id,
                content=f"Later planning turn {seq}",
                seq=seq,
            )

        full_history = await rebuild(main_id, conversation=await ConversationService.get_conversation(main_id))
        compacted_history = await ConversationMemoryManager(
            config=MemoryConfig(keep_messages=2),
            llm_service=_SummaryLLM(),
        ).manage_conversation_history(
            full_history,
            conversation_id=main_id,
            allow_background_checkpoint_refresh=False,
            summarize_even_if_under_limit=True,
        )

        assert all("When does Acme renewal close?" not in str(message.get("content")) for message in compacted_history)
        assert any("Summary of earlier planning." in str(message.get("content")) for message in compacted_history)

        recovered = await search_current_conversation(
            "Acme renewal",
            runtime=build_tool_runtime_context(
                call_id="current-search-after-compaction",
                conversation_id=main_id,
                user_id=_USER_ID,
                agent_id=_MAIN_AGENT,
            ),
        )
        assert "When does Acme renewal close?" in recovered
        assert "Private adjacent record" not in recovered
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
        assert "When does Acme renewal close?" in own_result

        # The main test agent attempting to read the second agent's conversation: rejected with
        # the same opaque error a missing conversation would produce.
        for blocked_id in (sub_id, seeded_two_agent_conversations["foreign"]):
            with pytest.raises(ToolError, match="Conversation not found"):
                await read_conversation(blocked_id)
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


async def test_auto_recall_conversations_with_default_policy_respects_agent_scope(seeded_two_agent_conversations):
    """Enabling recall must retrieve keyword matches with the default policy.

    ``auto_recall_conversations`` wraps the same
    ``ConversationService.search_conversations_for_recall`` the tool uses, so
    a sub-agent's auto-recall can only see conversations it ran — even though
    both agents store conversations under the same user. Current and system
    conversations stay excluded, and opting out prevents recall. A surfaced
    source ID supports authorized drill-in beyond the recalled excerpt.
    """
    from framework.memory.auto_recall import auto_recall_conversations
    from framework.models.memory_policy import MemoryPolicy
    from tools.conversations._render import format_conversation_recall
    from tools.conversations.read_conversation import read_conversation

    main_id = seeded_two_agent_conversations["main"]
    sub_id = seeded_two_agent_conversations["sub"]
    policy = MemoryPolicy(conversation_auto_recall=True)

    main_matches = await auto_recall_conversations(
        memory_policy=policy,
        user_id=_USER_ID,
        agent_id=_MAIN_AGENT,
        query="Acme renewal",
    )
    assert main_matches is not None
    assert [match.conversation.id for match in main_matches] == [main_id]

    # The excerpt carries the source ID; drill-in must recover facts outside its window.
    for seq in range(1, 8):
        await ConversationService.add_user_message_part(
            conversation_id=main_id, content=f"Unrelated planning turn {seq}", seq=seq
        )
    await ConversationService.add_user_message_part(
        conversation_id=main_id, content="The final approver is Mira.", seq=8
    )
    excerpt = await format_conversation_recall(main_matches, max_total_chars=500, max_matches=1)
    assert excerpt is not None
    source_ids = re.findall(r'\[Conversation\] id="([^"]+)"', excerpt)
    assert source_ids == [main_id]
    assert "The final approver is Mira." not in excerpt
    _set_tool_context(_MAIN_AGENT)
    try:
        events = [
            event
            async for event in read_conversation.get().run(
                input={"target_conversation_id": source_ids[0]}, runtime=_runtime(_MAIN_AGENT), stream=False
            )
        ]
    finally:
        clear_context()
    results = [event.content["result"] for event in events if event.type == EventType.END]
    assert len(results) == 1, [(event.type, event.content) for event in events]
    result = results[0]
    assert "The final approver is Mira." in result
    assert "[end_of_conversation]" in result

    sub_matches = await auto_recall_conversations(
        memory_policy=policy,
        user_id=_USER_ID,
        agent_id=_SUB_AGENT,
        query="Acme renewal",
    )
    assert sub_matches is not None
    assert [match.conversation.id for match in sub_matches] == [sub_id]

    system_conversation = await ConversationService.create_conversation(
        owner_user_id=_USER_ID, agent_id=_MAIN_AGENT, origin_type=SYSTEM_CHAT_ORIGIN_TYPE
    )
    try:
        await ConversationService.add_user_message_part(
            conversation_id=system_conversation.id, content="Acme renewal", seq=0
        )
        excluded_matches = await auto_recall_conversations(
            memory_policy=policy,
            user_id=_USER_ID,
            agent_id=_MAIN_AGENT,
            query="Acme renewal",
            exclude_conversation_id=main_id,
        )
        assert excluded_matches == []
    finally:
        await ConversationService.delete_conversation(system_conversation.id)

    disabled_matches = await auto_recall_conversations(
        memory_policy=MemoryPolicy(), user_id=_USER_ID, agent_id=_MAIN_AGENT, query="Acme renewal"
    )
    assert disabled_matches is None
