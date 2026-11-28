"""A conversation's system prompt is rendered once per agent scope and never changes afterwards.

Each turn runs through the real chat endpoint implementation, request preparation, tool executor, sub-agent dispatch,
history rebuild and PostgreSQL; only the LLM is scripted. The root agent delegates to ResearchAgent on every turn, so
each turn makes two root model calls around one sub-agent call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
import json
import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import HTTPException
import pytest
import sqlalchemy as sa

from app.endpoints import execution, shared as shared_endpoints
from app.endpoints.shared import BaseAgentRequest
from framework.agents import shared_registry
from framework.agents.agent_factory import AgentFactory
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.context.tool_context import clear_context
from framework.database.base import ConversationGrantData
from framework.database.connection import get_database
from framework.execution import request_preparation
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext, StoredSystemPrompt
from framework.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY, goal_budget_context_payload
from framework.goals.models import GoalCreate
from framework.identity.principal import AuthenticatedPrincipal
from framework.memory import memory_service
from framework.models.inline_prompt_block import InlinePromptBlock
from framework.prompts import block_registry as block_registry_module
from framework.prompts.block_registry import prompt_block_registry
from framework.services import ServiceRegistry
from framework.services.conversation_service import ConversationService
from framework.services.conversation_system_prompts import SystemPromptScope, store_conversation_system_prompt
from framework.services.goal_follow_up_context import load_goal_follow_up_context
from framework.services.goal_service import GoalService
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.utils.mock_services import MockLLMService
from tools.goals import GOAL_SKILL_NAME

pytestmark = [pytest.mark.integration, pytest.mark.database]

_CHILD_MARKER = "CHILD-BRIEF"
_TIMEZONE = "America/New_York"


def _text(message: dict[str, Any]) -> str:
    content = message["content"]
    return content if isinstance(content, str) else "\n".join(str(part.get("text", "")) for part in content)


def _newest_user(messages: list[dict[str, Any]]) -> dict[str, Any]:
    return [message for message in messages if message.get("role") == "user"][-1]


def _newest_user_text(messages: list[dict[str, Any]]) -> str:
    return _text(_newest_user(messages))


def _principal(name: str) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"frozen-prompt-{uuid4().hex}"),
        tenant_name=os.environ["TENANT"],
        name=name,
        email=f"{name.split()[0].lower()}@example.com",
    )


class _DelegatingLLM(MockLLMService):
    """The root delegates once per turn to ResearchAgent and answers after its result.

    Records every root and sub-agent call, and awaits ``before_child_call`` before answering the sub-agent, which
    lands between the root's two model calls of that turn.
    """

    def __init__(self) -> None:
        super().__init__()
        self.root_calls: list[list[dict[str, Any]]] = []
        self.child_calls: list[list[dict[str, Any]]] = []
        self.before_child_call: Callable[[], Awaitable[None]] | None = None
        self.delegation_overrides: dict[str, str] = {}

    async def create_stream(self, messages, *args, **kwargs):  # type: ignore[override]
        tools = args[2] if len(args) > 2 else kwargs.get("tools")
        if tools and _CHILD_MARKER in _newest_user_text(messages):
            self.child_calls.append(messages)
            if self.before_child_call is not None:
                await self.before_child_call()
        elif tools:
            self.root_calls.append(messages)
        async for chunk in super().create_stream(messages, *args, **kwargs):
            yield chunk

    def _get_intelligent_response(self, messages, tools):
        if not tools:
            return "Frozen prompt", None  # conversation title
        last_user = max(index for index, message in enumerate(messages) if message.get("role") == "user")
        answered = any(message.get("role") == "tool" for message in messages[last_user:])
        if _CHILD_MARKER in _newest_user_text(messages) or answered:
            return "done", None
        assert "ResearchAgent" in {tool["function"]["name"] for tool in tools}
        arguments = json.dumps(
            {"message": f"{_CHILD_MARKER} {uuid4().hex}", "blocking": True, **self.delegation_overrides}
        )
        delegation = SimpleNamespace(name="ResearchAgent", arguments=arguments)
        return None, [SimpleNamespace(id=f"call_{uuid4().hex}", function=delegation)]


class _Conversation:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.llm = _DelegatingLLM()
        self.agent_id = ""
        self.failed_reads = 0
        self.principal = _principal("Ada Lovelace")

    async def share_with(self, conversation_id: str, member: AuthenticatedPrincipal) -> None:
        await (await get_database()).upsert_conversation_grant(
            ConversationGrantData(
                conversation_id=conversation_id,
                grantee_type="user",
                grantee_id=member.user_id,
                access_level="editor",
                grant_source="direct_share",
            )
        )

    async def start(self) -> None:
        register_runtime_catalog_modules()
        db = await get_database()
        await bootstrap_tenant(db)
        agent = await db.get_agent_by_name("MainAgent")
        assert agent is not None
        self.agent_id = agent.id
        self.monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))
        ServiceRegistry.register("llm_service", self.llm)

    def set_company(self, name: str) -> None:
        async def overview() -> dict[str, str | None]:
            return {"company_name": name, "website_url": None, "overview": None}

        block = prompt_block_registry.get_block("company_context")
        assert block is not None
        self.monkeypatch.setitem(block.builder.__globals__, "get_tenant_overview", overview)
        prompt_block_registry._cache.clear()

    def set_today(self, moment: datetime) -> None:
        self.monkeypatch.setattr(request_preparation, "eval_environment_now", lambda _environment: moment)

    async def remember(self, fact: str, principal: AuthenticatedPrincipal | None = None) -> None:
        await memory_service.create_memory((principal or self.principal).user_id, fact)

    async def start_goal(self, conversation_id: str) -> None:
        await GoalService.create_goal(
            GoalCreate(
                conversation_id=conversation_id,
                objective="Confirm the renewal call with Priya",
                created_by_user_id=self.principal.user_id,
                actor_type="user",
                actor_id=self.principal.user_id,
                metadata={
                    GOAL_BUDGET_CONTEXT_METADATA_KEY: goal_budget_context_payload(self.principal.runtime_budget_context)
                },
            )
        )

    async def wake(self, conversation_id: str, request_context: RuntimeContext) -> None:
        """Run one hidden root turn as unattended goal and follow-up wakes do: a bare runtime context."""
        clear_context()
        set_full_context_fixture(bearer_token=None, tenant_id=os.environ["TENANT"], user_id=self.principal.user_id)
        try:
            agent = await AgentFactory.create_from_db(self.agent_id)
            assert agent is not None
            seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=2)
            message_id = f"msg_{uuid4().hex[:10]}"
            root_call_id = f"agent_{uuid4().hex[:10]}"
            await ConversationService.add_user_message_part(
                conversation_id=conversation_id,
                content="Goal check-in",
                seq=seq,
                part_id=message_id,
                root_call_id=root_call_id,
            )
            async for _event in agent.run(
                input="Goal check-in",
                stream=False,
                verbose=False,
                call_id=root_call_id,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=[],
                initial_seq=seq + 1,
                user_id=self.principal.user_id,
                request_context=request_context,
            ):
                pass
        finally:
            clear_context()

    def fail_company_context(self) -> None:
        async def unavailable() -> dict[str, str | None]:
            self.failed_reads += 1
            raise ConnectionError("brand settings unavailable")

        block = prompt_block_registry.get_block("company_context")
        assert block is not None
        self.monkeypatch.setitem(block.builder.__globals__, "get_tenant_overview", unavailable)
        prompt_block_registry._cache.clear()

    def fail_memory_reads(self) -> None:
        async def unavailable(*_args: Any, **_kwargs: Any) -> list[Any]:
            self.failed_reads += 1
            raise ConnectionError("memory store unavailable")

        self.monkeypatch.setattr(memory_service, "list_core_memories", unavailable)

    async def send(
        self,
        text: str,
        conversation_id: str | None = None,
        principal: AuthenticatedPrincipal | None = None,
        **overrides: Any,
    ) -> str:
        response = await execution._chat_with_agent_impl(
            request=BaseAgentRequest(
                message=text,
                message_id=f"message_{uuid4().hex}",
                conversation_id=conversation_id,
                client_timezone=_TIMEZONE,
                stream=False,
                **overrides,
            ),
            id=self.agent_id,
            current_user=principal or self.principal,
            credentials=None,
        )
        return response["conversation_id"]


async def _delete_stored_prompts(conversation_id: str) -> None:
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("DELETE FROM conversation_system_prompts WHERE conversation_id = :id"), {"id": conversation_id}
        )


async def _stored_prompts(conversation_id: str) -> dict[str, str]:
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.text("SELECT scope_key, content FROM conversation_system_prompts WHERE conversation_id = :id"),
            {"id": conversation_id},
        )
    return {row.scope_key: row.content for row in rows}


def _system(messages: list[dict[str, Any]]) -> str:
    assert messages[0]["role"] == "system"
    return _text(messages[0])


async def test_system_prompt_bytes_survive_memory_date_and_catalog_changes(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a later turn, a mid-turn model call, or a sub-agent's later invocation sends a system prompt that
    differs from the one its scope sent first, when a turn's local date moves into or out of the system prompt, or
    when a rebuilt turn's user message changes bytes."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    conversation.set_company("Initech")
    conversation.set_today(datetime(2026, 3, 2, 15, tzinfo=UTC))
    await conversation.remember("Prefers metric units.")
    conversation.llm.before_child_call = lambda: conversation.remember("Owns a sailboat.")

    conversation_id = await conversation.send("What changed this week?")
    first_root, mid_turn_root = conversation.llm.root_calls
    (first_child,) = conversation.llm.child_calls
    root_system = _system(first_root)
    child_system = _system(first_child)
    assert "Initech" in root_system
    assert "Prefers metric units." in root_system
    assert "Local date" not in root_system and "<local_date" not in root_system
    assert child_system != root_system
    assert _system(mid_turn_root) == root_system
    first_user_message = _newest_user(first_root)
    assert '<local_date timezone="America/New_York">Monday, 2026-03-02</local_date>' in _text(first_user_message)

    conversation.llm.before_child_call = None
    conversation.set_company("Globex")
    conversation.set_today(datetime(2026, 3, 3, 15, tzinfo=UTC))
    await conversation.remember("Lives in Lisbon.")
    await conversation.send("And what about tomorrow?", conversation_id)

    second_root, second_mid_turn_root = conversation.llm.root_calls[2:]
    (second_child,) = conversation.llm.child_calls[1:]
    assert _system(second_root) == root_system
    assert _system(second_mid_turn_root) == root_system
    assert _system(second_child) == child_system
    assert sorted((await _stored_prompts(conversation_id)).values()) == sorted([root_system, child_system])
    replayed_first_user = next(
        message for message in second_root if message.get("role") == "user" and "What changed" in _text(message)
    )
    assert _text(replayed_first_user) == _text(first_user_message)
    assert '<local_date timezone="America/New_York">Tuesday, 2026-03-03</local_date>' in _newest_user_text(second_root)

    await conversation.send("Start over.")
    fresh_root_system = _system(conversation.llm.root_calls[4])
    assert "Globex" in fresh_root_system
    assert "Owns a sailboat." in fresh_root_system and "Lives in Lisbon." in fresh_root_system


async def test_a_conversation_without_a_stored_prompt_stores_one_on_its_next_request(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a conversation that predates stored prompts keeps rendering its system prompt live instead of
    storing the one its next request sends."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    conversation.set_company("Initech")
    conversation_id = await conversation.send("Hello there.")
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("DELETE FROM conversation_system_prompts WHERE conversation_id = :id"), {"id": conversation_id}
        )

    conversation.set_company("Globex")
    await conversation.send("Next question.", conversation_id)
    stored_root = _system(conversation.llm.root_calls[2])
    assert "Globex" in stored_root
    assert stored_root in (await _stored_prompts(conversation_id)).values()

    conversation.set_company("Hooli")
    await conversation.send("One more.", conversation_id)
    assert _system(conversation.llm.root_calls[4]) == stored_root


async def _stored_prompt_count(user_id: str) -> int:
    db = await get_database()
    async with db.async_session_factory() as session:
        return (
            await session.execute(
                sa.text(
                    "SELECT count(*) FROM conversation_system_prompts prompt "
                    "JOIN conversations conversation ON conversation.id = prompt.conversation_id "
                    "WHERE conversation.owner_user_id = :user_id"
                ),
                {"user_id": user_id},
            )
        ).scalar_one()


@pytest.mark.parametrize("failure", ["memory", "company_context"])
async def test_a_system_block_failure_at_first_render_fails_the_request(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """Fails when the first render of a conversation's system prompt silently omits a block that failed, which would
    store a degraded prompt for the rest of the conversation."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    await conversation.remember("Prefers metric units.")
    if failure == "memory":
        conversation.fail_memory_reads()
    else:
        conversation.fail_company_context()

    with pytest.raises(HTTPException) as raised:
        await conversation.send("Hello there.")
    assert raised.value.status_code == 500
    assert conversation.llm.root_calls == []
    assert await _stored_prompt_count(conversation.principal.user_id) == 0
    # The user's message was admitted before preparation, so it survives the failed turn for a retry.
    db = await get_database()
    async with db.async_session_factory() as session:
        parts = (
            await session.execute(
                sa.text(
                    "SELECT part.part_type, part.content FROM conversation_parts part "
                    "JOIN conversations conversation ON conversation.id = part.conversation_id "
                    "WHERE conversation.owner_user_id = :user_id ORDER BY part.seq"
                ),
                {"user_id": conversation.principal.user_id},
            )
        ).all()
    assert [tuple(part) for part in parts] == [("user", "Hello there."), ("agent_text", "**Error**: Agent run failed.")]


async def test_a_block_that_renders_nothing_is_not_a_failure(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a block that renders nothing by design (no brand settings, no memories) fails the first render."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    conversation.set_company("")

    conversation_id = await conversation.send("Hello there.")
    root_system = _system(conversation.llm.root_calls[0])
    assert "<company_context>" not in root_system and "<user_memory>" not in root_system
    assert root_system in (await _stored_prompts(conversation_id)).values()


async def test_later_requests_do_not_render_system_blocks(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request in a conversation whose root and sub-agent prompts are stored still renders their
    system-placed blocks: with every system block's source failing, the request must still succeed."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    conversation.set_company("Initech")
    await conversation.remember("Prefers metric units.")
    conversation_id = await conversation.send("Hello there.")
    root_system = _system(conversation.llm.root_calls[0])
    child_system = _system(conversation.llm.child_calls[0])

    conversation.fail_company_context()
    conversation.fail_memory_reads()
    await conversation.send("Next question.", conversation_id)
    assert conversation.failed_reads == 0
    assert _system(conversation.llm.root_calls[2]) == root_system
    assert _system(conversation.llm.child_calls[1]) == child_system


_OVERRIDE = "<response_preferences_override>"


async def test_a_response_preference_override_applies_to_its_own_turn_only(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a per-request voice override or a sub-agent tool-call voice override changes a stored system
    prompt, misses its own turn, leaks into a later turn, or changes how earlier turns replay."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    llm = conversation.llm
    conversation_id = await conversation.send("Turn one.")
    await conversation.send("Turn two.", conversation_id)
    root_system = _system(llm.root_calls[0])
    child_system = _system(llm.child_calls[0])
    turn_two_messages = [_text(message) for message in llm.root_calls[2] if message.get("role") == "user"]

    llm.delegation_overrides = {"voice": "candid"}
    await conversation.send("Turn three.", conversation_id, voice="quirky")
    turn_three_root = llm.root_calls[4]
    assert _system(turn_three_root) == root_system
    assert [_text(message) for message in turn_three_root if message.get("role") == "user"][:-1] == turn_two_messages
    turn_three_user = _newest_user_text(turn_three_root)
    assert _OVERRIDE in turn_three_user and "Voice: Quirky" in turn_three_user
    turn_three_child = llm.child_calls[2]
    assert _system(turn_three_child) == child_system
    child_user = _newest_user_text(turn_three_child)
    assert _OVERRIDE in child_user and "Voice: Candid" in child_user and "Quirky" not in child_user
    assert sorted((await _stored_prompts(conversation_id)).values()) == sorted([root_system, child_system])

    llm.delegation_overrides = {}
    await conversation.send("Turn four.", conversation_id)
    turn_four_root = llm.root_calls[6]
    assert _system(turn_four_root) == root_system
    assert _OVERRIDE not in _newest_user_text(turn_four_root)
    assert _OVERRIDE not in _newest_user_text(llm.child_calls[3])
    replayed_turn_three = [message for message in turn_four_root if message.get("role") == "user"][-2]
    assert _text(replayed_turn_three) == turn_three_user


async def test_each_participant_of_a_shared_conversation_has_their_own_system_prompt(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an editor taking a turn in a conversation another user started receives that user's identity or
    memory in the system prompt, or when either participant's prompt changes after the other's turn."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    llm = conversation.llm
    member = _principal("Bo Diddley")
    await conversation.remember("Owner prefers metric units.")
    await conversation.remember("Member supports Arsenal.", member)
    conversation_id = await conversation.send("Hello from the owner.")
    owner_system = _system(llm.root_calls[0])
    assert "Ada Lovelace" in owner_system and "Owner prefers metric units." in owner_system

    await conversation.share_with(conversation_id, member)
    await conversation.send("Hello from the member.", conversation_id, principal=member)
    member_system = _system(llm.root_calls[2])
    assert "Bo Diddley" in member_system and "bo@example.com" in member_system
    assert "Member supports Arsenal." in member_system
    for owner_detail in ("Ada Lovelace", "ada@example.com", "Owner prefers metric units."):
        assert owner_detail not in member_system
    assert "Owner prefers metric units." not in _system(llm.child_calls[1])

    await conversation.send("Owner again.", conversation_id)
    assert _system(llm.root_calls[4]) == owner_system
    assert len(await _stored_prompts(conversation_id)) == 4


async def test_goal_mode_guidance_rides_each_goal_turn_and_leaves_with_the_goal(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a goal started after a conversation's first turn never reaches the model (its guidance on the turn,
    the goal skill in the turn's listing), when an unattended goal wake misses the guidance, or when either outlives
    the goal: after it ends the conversation's original stored prompt is sent again."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    llm = conversation.llm
    conversation_id = await conversation.send("Turn one.")
    root_system = _system(llm.root_calls[0])
    assert "<goal_mode>" not in root_system
    assert f"<name>{GOAL_SKILL_NAME}</name>" not in root_system

    await conversation.start_goal(conversation_id)
    await conversation.send("Turn two.", conversation_id)
    turn_two = llm.root_calls[2]
    goal_system = _system(turn_two)
    assert f"<name>{GOAL_SKILL_NAME}</name>" in goal_system
    assert "<goal_mode>" not in goal_system
    assert "<goal_mode>" in _newest_user_text(turn_two)

    follow_up = await load_goal_follow_up_context(conversation_id=conversation_id)
    assert follow_up is not None
    await conversation.wake(conversation_id, follow_up.request_context)
    wake_call = llm.root_calls[4]
    assert "<goal_mode>" in _newest_user_text(wake_call)
    assert "<goal_mode>" not in _system(wake_call)

    await GoalService.cancel_conversation_goal(conversation_id, user_id=conversation.principal.user_id)
    await conversation.send("Turn four.", conversation_id)
    turn_four = llm.root_calls[-2]
    assert _system(turn_four) == root_system
    assert "<goal_mode>" not in _newest_user_text(turn_four)


async def test_a_bare_wake_does_not_store_the_conversation_system_prompt(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an existing conversation whose first request without a stored prompt is an unattended goal wake
    stores that wake's identity-less system prompt for the rest of the conversation."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    llm = conversation.llm
    conversation_id = await conversation.send("Turn one.")
    await _delete_stored_prompts(conversation_id)
    await conversation.start_goal(conversation_id)

    follow_up = await load_goal_follow_up_context(conversation_id=conversation_id)
    assert follow_up is not None
    await conversation.wake(conversation_id, follow_up.request_context)
    assert "<current_user>" not in _system(llm.root_calls[2])
    assert await _stored_prompts(conversation_id) == {}

    await conversation.send("Turn three.", conversation_id)
    stored_root = _system(llm.root_calls[-2])
    assert "<current_user>" in stored_root and "Ada Lovelace" in stored_root
    assert stored_root in (await _stored_prompts(conversation_id)).values()


async def _assigned_knowledge_base(conversation: _Conversation, name: str) -> str:
    kb = make_knowledge_base(
        name=name, description=f"{name} for scope tests", tenant=os.environ["TENANT"], is_public=True
    )
    await kb.save_to_database(is_active=True, processing_status="ready")
    db = await get_database()
    assert await db.assign_knowledge_base(conversation.agent_id, kb.id)
    return kb.id


async def test_a_changed_request_scope_gets_its_own_prompt_and_a_repeated_scope_reuses_it(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn that selects different knowledge bases keeps the previous turn's listing, when returning to
    an earlier selection renders a new prompt instead of reusing that selection's stored one, or when a memory saved
    between turns of one selection changes its prompt."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    llm = conversation.llm
    alpha = await _assigned_knowledge_base(conversation, f"Alpha handbook {uuid4().hex[:6]}")
    beta = await _assigned_knowledge_base(conversation, f"Beta handbook {uuid4().hex[:6]}")

    conversation_id = await conversation.send("Turn one.", knowledge_bases=[alpha])
    alpha_system = _system(llm.root_calls[0])
    assert "Alpha handbook" in alpha_system and "Beta handbook" not in alpha_system

    await conversation.remember("Prefers metric units.")
    await conversation.send("Turn two.", conversation_id, knowledge_bases=[alpha])
    assert _system(llm.root_calls[2]) == alpha_system

    await conversation.send("Turn three.", conversation_id, knowledge_bases=[beta])
    beta_system = _system(llm.root_calls[4])
    assert "Beta handbook" in beta_system and "Alpha handbook" not in beta_system

    await conversation.send("Turn four.", conversation_id, knowledge_bases=[alpha])
    assert _system(llm.root_calls[6]) == alpha_system
    stored_roots = [content for content in (await _stored_prompts(conversation_id)).values() if "handbook" in content]
    assert sorted(stored_roots) == sorted([alpha_system, beta_system])


async def test_a_caller_system_block_edit_takes_effect_on_the_next_turn(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a system-placed request prompt block edited mid-conversation (an Agent Lab block edit or applied
    recommendation) keeps sending the block's first version."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    llm = conversation.llm
    monkeypatch.setattr(shared_endpoints, "is_tenant_admin_principal", AsyncMock(return_value=True))

    def lab_block(body: str) -> list[InlinePromptBlock]:
        return [InlinePromptBlock(name="lab_rules", message="system", mode="cached", scope="conversation", body=body)]

    conversation_id = await conversation.send("Turn one.", prompt_blocks=lab_block("Answer in haiku."))
    first_system = _system(llm.root_calls[0])
    assert "Answer in haiku." in first_system

    await conversation.send("Turn two.", conversation_id, prompt_blocks=lab_block("Answer in limericks."))
    second_system = _system(llm.root_calls[2])
    assert "Answer in limericks." in second_system and "Answer in haiku." not in second_system

    await conversation.send("Turn three.", conversation_id, prompt_blocks=lab_block("Answer in limericks."))
    assert _system(llm.root_calls[4]) == second_system


async def test_a_slow_block_within_the_build_budget_renders_the_first_prompt(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a first render fails on a block slower than the per-block cap of later, degrading builds while the
    whole build is still inside its budget."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    monkeypatch.setattr(block_registry_module, "_PROMPT_BLOCK_BUILDER_TIMEOUT_SECONDS", 0.05)

    async def slow_overview() -> dict[str, str | None]:
        await asyncio.sleep(0.3)
        return {"company_name": "Initech", "website_url": None, "overview": None}

    block = prompt_block_registry.get_block("company_context")
    assert block is not None
    monkeypatch.setitem(block.builder.__globals__, "get_tenant_overview", slow_overview)
    prompt_block_registry._cache.clear()

    conversation_id = await conversation.send("Hello there.")
    root_system = _system(conversation.llm.root_calls[0])
    assert "Initech" in root_system
    assert root_system in (await _stored_prompts(conversation_id)).values()


async def test_concurrent_first_renders_of_one_scope_both_send_the_stored_winner(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
) -> None:
    """Fails when two first renders of the same conversation scope racing to store (sibling sub-agent calls) can
    each send their own prompt, or leave more than one stored row."""
    owner = _principal("Ada Lovelace")
    conversation = await ConversationService.create_conversation(owner_user_id=owner.user_id, title="Race")
    renders = [StoredSystemPrompt(f"<agent_prompt>Render {index}</agent_prompt>", (), ()) for index in range(2)]

    scope = SystemPromptScope(key="race-scope", user_id=owner.user_id, agent_key="agent:Race", delegated=True)

    stored = await asyncio.gather(
        *(store_conversation_system_prompt(conversation.id, scope, render) for render in renders)
    )

    assert stored[0] == stored[1]
    assert stored[0] in renders
    assert await _stored_prompts(conversation.id) == {"race-scope": stored[0].content}


async def test_a_per_request_retrieval_mode_change_rebuilds_the_prompt(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn with a different retrieval mode (which decides the KB retrieval tools) reuses the previous
    mode's stored prompt, or when returning to the first mode renders again instead of reusing its prompt."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    llm = conversation.llm

    conversation_id = await conversation.send("Turn one.", retrieval_mode="both")
    both_system = _system(llm.root_calls[0])
    roots_after_turn_one = len(await _stored_prompts(conversation_id))
    await conversation.send("Turn two.", conversation_id, retrieval_mode="automatic")
    assert len(await _stored_prompts(conversation_id)) > roots_after_turn_one

    stored_before_turn_three = await _stored_prompts(conversation_id)
    await conversation.send("Turn three.", conversation_id, retrieval_mode="both")
    assert _system(llm.root_calls[4]) == both_system
    assert await _stored_prompts(conversation_id) == stored_before_turn_three


async def test_a_wake_sends_the_newest_stored_root_prompt_of_its_user(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an unattended wake in a conversation with a stored root prompt sends a prompt of its own (without
    the user's identity) instead of the newest stored one, or stores a row."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    llm = conversation.llm
    alpha = await _assigned_knowledge_base(conversation, f"Alpha handbook {uuid4().hex[:6]}")
    beta = await _assigned_knowledge_base(conversation, f"Beta handbook {uuid4().hex[:6]}")

    conversation_id = await conversation.send("Turn one.", knowledge_bases=[alpha])
    alpha_system = _system(llm.root_calls[0])
    assert "<current_user>" in alpha_system and "Ada Lovelace" in alpha_system
    await conversation.wake(
        conversation_id, RuntimeContext(memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT)
    )
    assert _system(llm.root_calls[2]) == alpha_system

    await conversation.send("Turn two.", conversation_id, knowledge_bases=[beta])
    beta_system = _system(llm.root_calls[4])
    stored = await _stored_prompts(conversation_id)
    await conversation.wake(
        conversation_id, RuntimeContext(memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT)
    )
    assert _system(llm.root_calls[6]) == beta_system
    assert await _stored_prompts(conversation_id) == stored
