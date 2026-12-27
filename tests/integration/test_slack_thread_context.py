"""A Slack turn's own thread reaches the model through the bot token, and only for that thread's participants.

Refs come from a real normalized Slack event and resolve through ``resolve_entities`` with the resolver startup
registers, against real PostgreSQL thread bindings, conversations and grants; only Slack HTTP is stubbed.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
import json
from typing import Any
from unittest.mock import AsyncMock
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.bundled.tools.conversations.read_slack_channel import read_slack_channel
from agentflow_core.context.entity_resolvers import (
    UnavailableContextRef,
    entity_resolvers_for_testing,
    resolve_entities,
)
from agentflow_core.context.tool_context import get_auth_principal, set_auth_principal, set_conversation_id
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.migration_models import Agent, Conversation, PersistenceOutbox, SlackUserLink
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.slack import http_dispatcher, thread_context
from agentflow_core.slack.events import SLACK_THREAD_GRANT_SOURCE, SLACK_THREAD_REF_SYSTEM, normalize_slack_event
from agentflow_core.slack.identity import slack_member_identity
from agentflow_core.slack.slack_integration_service import SlackIntegrationService
from agentflow_core.tools.content_trust import UNTRUSTED_EXTERNAL
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

TEAM_ID = "T0THREAD"
CHANNEL_ID = "C0THREAD"
THREAD_TS = "1737677000.000100"
TRIGGER_TS = "1737677100.000400"
BOT_TOKEN = "xoxb-thread-context-test"
OWNER = canonical_test_user_id("slack-thread-owner")
PARTICIPANT = slack_member_identity(TEAM_ID, "UPARTICIPANT")
OUTSIDER = canonical_test_user_id("slack-thread-outsider")


class _Slack:
    """Slack Web API stub serving one thread over two pages, with the turn's own message last."""

    def __init__(self) -> None:
        self.tokens: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("conversations.history", kwargs))
        return {"ok": True, "messages": [{"ts": THREAD_TS, "user": "UOWNER", "text": "channel context"}]}

    async def conversations_info(self, *, channel: str) -> dict[str, Any]:
        return {
            "ok": True,
            "channel": {
                "is_member": channel != "CUNJOINED",
                "is_private": channel == "CPRIVATE",
                "is_ext_shared": channel == "CSHARED",
            },
        }

    async def conversations_members(self, *, channel: str, limit: int) -> dict[str, Any]:
        return {"ok": True, "members": [] if channel == "COTHER" else ["UPARTICIPANT"]}

    async def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("conversations.replies", kwargs))
        assert (kwargs["channel"], kwargs["ts"]) == (CHANNEL_ID, THREAD_TS)
        if "cursor" not in kwargs:
            return {
                "ok": True,
                "messages": [
                    {"ts": THREAD_TS, "user": "UOWNER", "text": "Q3 renewal for Acme is at risk"},
                    {"ts": "1737677010.000200", "user": "UPARTICIPANT", "text": "Legal flagged the indemnity clause"},
                ],
                "has_more": True,
                "response_metadata": {"next_cursor": "page-2"},
            }
        assert kwargs["cursor"] == "page-2"
        return {
            "ok": True,
            "messages": [
                {
                    "ts": "1737677020.000300",
                    "bot_id": "B0AGENT",
                    "bot_profile": {"name": "Agent"},
                    "text": "Noted the indemnity concern",
                },
                {"ts": TRIGGER_TS, "user": "UPARTICIPANT", "text": "<@U0AGENT> what should we offer?"},
            ],
            "has_more": False,
            "response_metadata": {"next_cursor": ""},
        }

    async def users_info(self, *, user: str) -> dict[str, Any]:
        self.calls.append(("users.info", {"user": user}))
        names = {"UOWNER": "Dana Owner", "UPARTICIPANT": "Pat Participant"}
        return {"ok": True, "user": {"id": user, "profile": {"display_name": names[user]}}}


@contextmanager
def _requester(user_id: str | None, *, conversation_id: str, tenant: str) -> Iterator[None]:
    previous = get_auth_principal()
    if user_id == PARTICIPANT.user_id:
        principal = authenticated_principal_fixture(identity=PARTICIPANT, tenant_name=tenant)
    else:
        principal = authenticated_principal_fixture(user_id=user_id, tenant_name=tenant)
    set_auth_principal(principal)
    set_conversation_id(conversation_id)
    try:
        yield
    finally:
        set_auth_principal(previous)
        set_conversation_id(None)


@pytest.fixture
async def bound_thread(processing_tenant: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    agent_id, conversation_id, other_conversation_id = (str(uuid.uuid4()) for _ in range(3))
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name=f"Slack thread agent {agent_id}"))
        await session.commit()
        session.add_all(
            [
                Conversation(id=id, origin_type="slack_thread", agent_id=agent_id, owner_user_id=OWNER)
                for id in (conversation_id, other_conversation_id)
            ]
        )
        await session.commit()
    bot = SlackIntegrationService(bot_id=uuid.uuid4())
    await bot.save_bot(
        tenant_id=processing_tenant,
        agent_id=agent_id,
        name="Thread bot",
        commands=["/thread"],
        bot_scopes=["channels:history", "users:read"],
        is_active=True,
        updated_by_user_id="test-admin",
    )
    await bot.save_installation(
        tenant_id=processing_tenant,
        slack_team_id=TEAM_ID,
        bot_token=BOT_TOKEN,
        app_id="ATHREAD",
        installed_by_user_id="test-admin",
    )
    await bot.create_thread_binding(
        tenant_id=processing_tenant,
        slack_team_id=TEAM_ID,
        slack_channel_id=CHANNEL_ID,
        slack_thread_ts=THREAD_TS,
        conversation_id=conversation_id,
    )
    await ConversationService.upsert_grant(
        conversation_id=conversation_id,
        grantee_type="user",
        grantee_id=PARTICIPANT.user_id,
        access_level="editor",
        grant_source=SLACK_THREAD_GRANT_SOURCE,
        granted_by_user_id=PARTICIPANT.user_id,
    )
    slack = _Slack()

    def client(*, token: str, retry_handlers: list[Any]) -> _Slack:
        slack.tokens.append(token)
        return slack

    monkeypatch.setattr(thread_context, "AsyncWebClient", client)
    turn = normalize_slack_event(
        {
            "team_id": TEAM_ID,
            "event": {
                "type": "app_mention",
                "channel": CHANNEL_ID,
                "user": "UPARTICIPANT",
                "text": "<@U0AGENT> what should we offer?",
                "thread_ts": THREAD_TS,
                "ts": TRIGGER_TS,
            },
        }
    )
    assert turn is not None
    with entity_resolvers_for_testing({SLACK_THREAD_REF_SYSTEM: thread_context.resolve_slack_thread_entities}):
        yield {
            "tenant": processing_tenant,
            "receiver": bot,
            "agent_id": agent_id,
            "conversation_id": conversation_id,
            "other_conversation_id": other_conversation_id,
            "refs": [dict(ref) for ref in turn.context_refs],
            "slack": slack,
        }


@pytest.mark.parametrize("requester", [OWNER, PARTICIPANT.user_id], ids=["owner", "slack_thread_participant"])
async def test_thread_participant_gets_the_thread_read_with_the_bot_token(
    bound_thread: dict[str, Any], requester: str
) -> None:
    """Fails when a participant's own Slack turn does not see its thread through the installation bot token,
    loses author names, repeats the triggering message, or makes unbounded Slack calls."""
    with _requester(requester, conversation_id=bound_thread["conversation_id"], tenant=bound_thread["tenant"]):
        resolution = await resolve_entities(bound_thread["refs"], db=await get_database())

    assert resolution.unavailable == []
    [entity] = resolution.entities
    assert (entity.system, entity.type, entity.id) == ("slack_thread", "thread", f"{TEAM_ID}:{CHANNEL_ID}:{THREAD_TS}")
    assert json.loads(entity.content) == {
        "content_trust": "untrusted_external",
        "slack_thread": {"team_id": TEAM_ID, "channel_id": CHANNEL_ID, "thread_ts": THREAD_TS},
        "messages": [
            {
                "ts": THREAD_TS,
                "time": "2025-01-24T00:03:20.000100+00:00",
                "author_type": "user",
                "author_id": "UOWNER",
                "author": "Dana Owner",
                "text": "Q3 renewal for Acme is at risk",
            },
            {
                "ts": "1737677010.000200",
                "time": "2025-01-24T00:03:30.000200+00:00",
                "author_type": "user",
                "author_id": "UPARTICIPANT",
                "author": "Pat Participant",
                "text": "Legal flagged the indemnity clause",
            },
            {
                "ts": "1737677020.000300",
                "time": "2025-01-24T00:03:40.000300+00:00",
                "author_type": "bot",
                "author": "Agent",
                "text": "Noted the indemnity concern",
            },
        ],
    }
    slack = bound_thread["slack"]
    assert slack.tokens == [BOT_TOKEN]
    assert sorted(method for method, _ in slack.calls) == [
        "conversations.replies",
        "conversations.replies",
        "users.info",
        "users.info",
    ]


@pytest.mark.parametrize("case", ["thread_bound_to_another_conversation", "requester_not_a_participant"])
async def test_thread_is_not_read_outside_its_conversation_or_for_non_participants(
    bound_thread: dict[str, Any], case: str
) -> None:
    """Fails when a ref naming a bound Slack thread reads it through the bot from another conversation's run, or
    for a requester who neither owns the conversation nor took part in the Slack thread."""
    conversation_id, requester = {
        "thread_bound_to_another_conversation": (bound_thread["other_conversation_id"], OWNER),
        "requester_not_a_participant": (bound_thread["conversation_id"], OUTSIDER),
    }[case]
    with _requester(requester, conversation_id=conversation_id, tenant=bound_thread["tenant"]):
        resolution = await resolve_entities(bound_thread["refs"], db=await get_database())

    assert resolution.entities == []
    assert resolution.unavailable == [
        UnavailableContextRef(
            system="slack_thread", type="thread", id=f"{TEAM_ID}:{CHANNEL_ID}:{THREAD_TS}", reason="unavailable"
        )
    ]
    assert bound_thread["slack"].tokens == []
    assert bound_thread["slack"].calls == []


def _history_runtime(bound_thread, user):
    return build_tool_runtime_context(
        call_id="history",
        tenant_id=bound_thread["tenant"],
        user_id=user,
        conversation_id=bound_thread["conversation_id"],
        request_context=RuntimeContext(memory_enabled=False, origin_type="slack_thread"),
    )


async def test_linked_requester_needs_a_link_in_the_bound_workspace(bound_thread):
    runtime = _history_runtime(bound_thread, OWNER)
    async with get_async_session() as session:
        session.add(SlackUserLink(slack_team_id="TOTHER", slack_user_id="UPARTICIPANT", principal_id=OWNER))
        await session.commit()
        with pytest.raises(ToolError, match="unavailable"):
            await read_slack_channel("CPUBLIC", runtime=runtime)
        assert not bound_thread["slack"].calls
        session.add(SlackUserLink(slack_team_id=TEAM_ID, slack_user_id="UPARTICIPANT", principal_id=OWNER))
        await session.commit()
    result = await read_slack_channel("CPUBLIC", runtime=runtime)
    assert result["messages"][0]["text"] == "channel context"


@pytest.mark.parametrize("channel", [None, "CPUBLIC"])
async def test_channel_history_uses_bound_bot_only(bound_thread, channel):
    runtime = _history_runtime(bound_thread, PARTICIPANT.user_id)
    result = await read_slack_channel(channel, runtime=runtime)
    assert bound_thread["slack"].tokens == [BOT_TOKEN]
    assert bound_thread["slack"].calls[0][1]["channel"] == (channel or CHANNEL_ID)
    assert result["messages"][0]["text"] == "channel context"
    assert result["content_trust"] == UNTRUSTED_EXTERNAL


@pytest.mark.parametrize(
    ("channel", "user"),
    [
        ("COTHER", PARTICIPANT.user_id),
        ("CUNJOINED", PARTICIPANT.user_id),
        ("CPRIVATE", PARTICIPANT.user_id),
        ("CSHARED", PARTICIPANT.user_id),
        (None, OUTSIDER),
        ("CPUBLIC", OWNER),
    ],
)
async def test_channel_access_denied_before_reading_history(bound_thread, channel, user):
    runtime = _history_runtime(bound_thread, user)
    with pytest.raises(ToolError, match="unavailable"):
        await read_slack_channel(channel, runtime=runtime)
    assert not bound_thread["slack"].calls


async def test_bound_peer_turns_are_finite_even_with_concurrent_delivery(
    bound_thread: dict[str, Any], monkeypatch
) -> None:
    tenant = bound_thread["tenant"]
    receiver = bound_thread["receiver"]
    peer = SlackIntegrationService(bot_id=uuid.uuid4())
    thread = {
        "tenant_id": tenant,
        "slack_team_id": TEAM_ID,
        "slack_channel_id": CHANNEL_ID,
        "slack_thread_ts": THREAD_TS,
    }
    binding = await receiver.get_thread_binding(**thread)
    await peer.save_bot(
        tenant_id=tenant,
        agent_id=bound_thread["agent_id"],
        name="Peer",
        commands=["/peer"],
        bot_scopes=["channels:history"],
        is_active=True,
        updated_by_user_id="test-admin",
    )
    await peer.save_installation(
        tenant_id=tenant,
        slack_team_id=TEAM_ID,
        bot_token="xoxb-peer",
        app_id="APEER",
        bot_user_id="UPEER",
        installed_by_user_id="test-admin",
    )

    async def claim(ts: str):
        return await receiver.claim_peer_turn(tenant, binding, "UPEER", ts)

    assert await claim(TRIGGER_TS) is None
    await peer.create_thread_binding(**thread, conversation_id=bound_thread["other_conversation_id"])
    await receiver.start_human_turn(tenant, binding.conversation_id, THREAD_TS)
    # No incoming bot callback. The recipient must read the exact reply, skipping the parent.
    await peer.notify_thread_peers(tenant, TEAM_ID, CHANNEL_ID, THREAD_TS, TRIGGER_TS, "channel")
    async with get_async_session() as session:
        [delivery] = (
            await session.scalars(
                sa.select(PersistenceOutbox.payload).where(
                    PersistenceOutbox.handler == http_dispatcher.HANDLER_SLACK_EVENT_CALLBACK
                )
            )
        ).all()
    assert delivery["bot_id"] == str(receiver.bot_id)
    client = bound_thread["slack"]
    client.conversations_replies = AsyncMock(
        return_value={
            "ok": True,
            "messages": [
                {"ts": THREAD_TS},
                {
                    "ts": TRIGGER_TS,
                    "thread_ts": THREAD_TS,
                    "user": "UPEER",
                    "bot_id": "BPEER",
                    "blocks": [{"type": "markdown", "text": "Choose a color?"}],
                },
            ],
        }
    )

    def recipient_client(token):
        assert token == BOT_TOKEN
        return client

    monkeypatch.setattr(http_dispatcher, "_slack_client_factory", recipient_client)
    dispatcher = http_dispatcher.SlackHttpDispatcher(integration_service=receiver)
    dispatcher.dispatch_turn = AsyncMock()
    await dispatcher.dispatch_peer_reply(delivery["payload"], tenant)
    routed = dispatcher.dispatch_turn.await_args.kwargs["turn"]
    assert (routed.text, routed.user_id, routed.message_ts) == ("Choose a color?", "UPEER", TRIGGER_TS)
    results = await asyncio.gather(claim(TRIGGER_TS), claim(TRIGGER_TS))
    assert [r.id for r in results if r is not None] == [peer.bot_id]
    await receiver.start_human_turn(tenant, binding.conversation_id, THREAD_TS)
    assert await claim("1737677101.000400") is None
    await receiver.start_human_turn(tenant, binding.conversation_id, "1737677102.000400")
    assert await claim(TRIGGER_TS) is None
    assert (await claim("1737677103.000400")).id == peer.bot_id
