"""Concurrent foreground children keep their durable event positions through SSE and reload."""

import asyncio
import json
import uuid

import pytest

from agentflow_core.app import agent_chat_execution
from agentflow_core.app.conversations.timeline_service import TimelineBuilder
from agentflow_core.app.endpoints.detached_stream import agent_turn_http_response
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_timeline_store import ConversationTimelineStore
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.tools.background_children import ProviderCall, ToolUse, background_children

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_concurrent_children_keep_nested_event_positions_in_stream_and_reload(monkeypatch, prepared_catalog):
    """Fails if the parent renumbers already-persisted child text or nested tool events.

    Both real child turn loops must reach the provider before either can continue;
    no sleeps or shared-tenant agents determine whether concurrency was exercised.
    Only the provider is scripted; dispatch, tools, SSE, outbox and PostgreSQL are real.
    """
    entered = set()
    both_entered = asyncio.Event()

    async def script(call: ProviderCall):
        if call.agent == "MainAgent":
            if call.last_tool_results():
                return ["Parent after both children."]
            return [
                "Parent before children.",
                ToolUse("ResearchAgent", {"message": "Sequence QA research", "blocking": True}),
                ToolUse("DefaultSubAgent", {"message": "Sequence QA default", "blocking": True}),
            ]
        if call.last_tool_results():
            return [f"{call.agent} after nested tool."]
        entered.add(call.agent)
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=20)
        return [f"{call.agent} before nested tool.", ToolUse("load_wiki", {"action": "list"})]

    async with background_children(monkeypatch, prepared_catalog) as start:
        harness = await start(script)
        principal = authenticated_principal_fixture(user_id=harness.user_id, tenant_name=harness.tenant)
        response = await agent_chat_execution.execute_agent_chat(
            request=BaseAgentRequest(
                message="Run concurrent sequence QA.",
                message_id=f"seq_qa_{uuid.uuid4().hex}",
                conversation_id=harness.conversation_id,
                stream=True,
                verbose=True,
            ),
            id=harness.agent_ids["MainAgent"],
            current_user=principal,
            credentials=None,
            delivery=agent_turn_http_response,
        )
        frames = []
        async for chunk in response.body_iterator:
            frames.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
        live = [json.loads(line[6:]) for line in "".join(frames).splitlines() if line.startswith("data: {")]
        await drain_background_tasks()
        harness.assert_clean()
        assert entered == {"ResearchAgent", "DefaultSubAgent"}
        assert not [event for event in live if event["type"] == "error"]
        root = next(event["call_id"] for event in live if event["type"] == "start" and not event["parent_call_id"])
        children = {
            event["call_id"]
            for event in live
            if event["type"] == "start" and event["parent_call_id"] == root and event["content"].get("name") in entered
        }
        assert len(children) == 2
        nested = {
            event["call_id"] for event in live if event["type"] == "start" and event["parent_call_id"] in children
        }
        assert len(nested) == 2
        db = await get_database()
        # Two fresh reads exercise the same rebuild consumed by the timeline endpoint.
        for _ in range(2):
            loaded = await ConversationTimelineStore(db).get_conversation_timeline_data(
                harness.conversation_id, user_id=harness.user_id, run_limit=None
            )
            assert loaded is not None
            saved = [
                event
                for message in TimelineBuilder(loaded.parts, metrics=[]).build()
                for event in message.get("unifiedEvents", [])
            ]
            for call_id in nested | children:
                for kind in ("start", "end"):
                    emitted = next(e for e in live if e["call_id"] == call_id and e["type"] == kind)
                    restored = next(e for e in saved if e["call_id"] == call_id and e["type"] == kind)
                    assert restored["seq"] == emitted["seq"], (kind, call_id, restored["seq"], emitted["seq"])
            for child in children:
                emitted_text = [
                    e
                    for e in live
                    if e["call_id"] == child
                    and e["type"] == "delta"
                    and isinstance(e["content"], str)
                    and e.get("metadata", {}).get("content_type") != "reasoning"
                ]
                restored_text = [
                    e
                    for e in saved
                    if e["call_id"] == child
                    and e["type"] == "delta"
                    and isinstance(e["content"], str)
                    and e.get("metadata", {}).get("content_type") != "reasoning"
                ]
                assert "".join(e["content"] for e in emitted_text) == "".join(e["content"] for e in restored_text)
                nested_end = next(e["seq"] for e in live if e["type"] == "end" and e["parent_call_id"] == child)
                assert [e["seq"] for e in restored_text] == [
                    emitted_text[0]["seq"],
                    next(e["seq"] for e in emitted_text if e["seq"] > nested_end),
                ]
