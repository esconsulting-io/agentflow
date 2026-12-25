"""A Slack thread reply sent while the conversation's previous turn runs is answered after that turn ends.

The reply is submitted through the real conversation-turn admission guard against real PostgreSQL run rows; only
Slack HTTP and the agent's answer stream are stubbed.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest

from agentflow_core.app.agent_start_service import _ExecutionLifecycle, guard_conversation_turn_serialization
from agentflow_core.channels.runtime import ChannelRuntimeRequest
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.slack import agent_bridge
from agentflow_core.slack.agent_bridge import SLACK_QUEUED_TURN_EXPIRED_TEXT, SLACK_QUEUED_TURN_STATUS, SlackAgentBridge
from agentflow_core.slack.assistant_surface import SLACK_ASSISTANT_WORKING_STATUS
from agentflow_core.slack.events import SlackTurn, normalize_slack_event
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

OWNER = canonical_test_user_id("slack-in-flight-owner")
ANSWER = "Here is the follow-up answer."


class _AdmittedRuntime:
    """Admit each turn through the real conversation-turn guard, then stream a fixed answer."""

    def __init__(self, tenant: str) -> None:
        self._principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=tenant)
        self._tenant = tenant
        self.attempts = 0
        self.admitted: list[str] = []

    async def stream_turn(self, request: ChannelRuntimeRequest):  # noqa: ANN201
        assert request.conversation_id is not None
        self.attempts += 1
        lifecycle = _ExecutionLifecycle(tenant_name=self._tenant)
        await guard_conversation_turn_serialization(
            lifecycle=lifecycle,
            current_user=self._principal,
            conversation_id=request.conversation_id,
            lock_ttl_sec=30,
        )
        await lifecycle.release_conversation_turn_lock()
        self.admitted.append(request.message_id)
        yield {"type": "end", "content": {"result": ANSWER}}


class _SlackClient:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    async def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        self.posts.append(kwargs)
        return {"ok": True}


def _thread_reply() -> SlackTurn:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event_id": "Ev-reply",
            "event": {
                "type": "message",
                "channel_type": "channel",
                "channel": "C123",
                "user": "U123",
                "text": "and make it blue",
                "thread_ts": "1737677000.000001",
                "ts": "1737677020.000002",
            },
        }
    )
    assert turn is not None
    return turn


async def _running_turn() -> tuple[str, str]:
    conversation = await ConversationService.create_conversation(owner_user_id=OWNER)
    run = await ConversationService.create_run(
        conversation_id=conversation.id, user_id=OWNER, root_call_id=f"agent_{uuid4().hex}"
    )
    return conversation.id, run.id


async def test_reply_sent_during_a_running_turn_is_answered_after_it_finishes(processing_tenant: str) -> None:
    """Fails when a thread reply that meets an in-flight turn is rejected or reported as an internal error
    instead of being admitted after that turn completes and answered in the thread."""
    conversation_id, run_id = await _running_turn()
    runtime = _AdmittedRuntime(processing_tenant)
    client = _SlackClient()
    statuses: list[str] = []

    async def status_callback(status: str) -> None:
        statuses.append(status)

    reply = asyncio.create_task(
        SlackAgentBridge(runtime_service=runtime, slack_client=client, status_callback=status_callback).handle_turn(
            _thread_reply(), conversation_id=conversation_id
        )
    )
    async with asyncio.timeout(10):
        while SLACK_QUEUED_TURN_STATUS not in statuses:
            await asyncio.sleep(0.01)
    assert runtime.admitted == []
    assert client.posts == []

    await ConversationService.finalize_run(run_id, status="completed")
    async with asyncio.timeout(10):
        assistant_text = await reply

    assert assistant_text == ANSWER
    assert runtime.admitted == [_thread_reply().message_id]
    assert client.posts == [{"channel": "C123", "thread_ts": "1737677000.000001", "markdown_text": ANSWER}]
    assert statuses == [SLACK_QUEUED_TURN_STATUS, SLACK_ASSISTANT_WORKING_STATUS]


async def test_reply_still_blocked_at_the_wait_bound_gets_a_specific_message(
    processing_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reply whose conversation stays busy past the wait bound is run, waits forever, or is
    reported as an internal error instead of telling the user to resend it."""
    monkeypatch.setattr(agent_bridge, "SLACK_QUEUED_TURN_MAX_WAIT_SECONDS", 0.3)
    conversation_id, run_id = await _running_turn()
    runtime = _AdmittedRuntime(processing_tenant)
    client = _SlackClient()

    async with asyncio.timeout(10):
        assistant_text = await SlackAgentBridge(runtime_service=runtime, slack_client=client).handle_turn(
            _thread_reply(), conversation_id=conversation_id
        )

    assert assistant_text is None
    assert runtime.admitted == []
    assert runtime.attempts == 2
    assert client.posts == [
        {"channel": "C123", "thread_ts": "1737677000.000001", "markdown_text": SLACK_QUEUED_TURN_EXPIRED_TEXT}
    ]
    run = await ConversationService.get_run(run_id)
    assert run is not None and run.status == "running"
