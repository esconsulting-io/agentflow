"""A caller can reconnect to a detached run on a separate HTTP connection without replaying a paid turn."""

import asyncio
import json
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.endpoints import conversations, runs
from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.app.endpoints.detached_stream import _DetachedSseRelay
from agentflow_core.app.endpoints.sse_event_shapes import stream_run_started_event
from agentflow_core.config import settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationGrantData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.execution.detached_run_state import subscriber_count
from agentflow_core.execution.trace_phases import TracePhase
from agentflow_core.models.executable import Event, ExecutionContext
from agentflow_core.streaming.run_event_journal import RunEventJournal
from agentflow_core.utils.redis_pool import close_shared_redis, get_shared_redis
from tests.fixtures.prerequisites import require_env
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.mark.integration
async def test_http_reconnect_tails_live_frames_and_reports_trimmed_history(processing_tenant, monkeypatch):
    url = require_env("BUDGET_TEST_REDIS_URL", "the run event journal is replayed from a disposable Redis")
    monkeypatch.setattr(settings.settings, "REDIS_URL", url)
    await close_shared_redis()
    redis = await get_shared_redis()
    assert redis is not None
    principal = authenticated_principal_fixture(user_id="run-owner", tenant_name=processing_tenant)
    conversation = await ConversationService.create_conversation(owner_user_id=principal.user_id)
    root = f"agent_{uuid4().hex}"
    run = await ConversationService.create_run(
        conversation_id=conversation.id, user_id=principal.user_id, root_call_id=root
    )
    journal = RunEventJournal(redis, processing_tenant, conversation.id, root)
    await journal.start()
    relay = _DetachedSseRelay(
        journal=journal, conversation_id=conversation.id, root_call_id=root, include_trace_phases=True
    )
    context = ExecutionContext(call_id=root, root_call_id=root, conversation_id=conversation.id)
    await relay.publish(
        stream_run_started_event(conversation_id=conversation.id, root_call_id=root, conversation_run_id=run.id)
    )
    await relay.publish(TracePhase.start(context, "private_phase", "internal trace").start_event())
    origin = relay.stream()
    first, debug = await anext(origin), await anext(origin)
    await origin.aclose()
    assert first["sse_id"] == debug["sse_id"]
    route = first["content"]["run_events_url"]
    assert route == f"/api/v1/runs/{run.id}/events"
    app = FastAPI()
    app.include_router(runs.router, prefix="/api/v1")
    app.include_router(conversations.router, prefix="/api/v1")
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal
    app.dependency_overrides[resolve_conversation_principal] = lambda: principal
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            legacy = f"/api/v1/conversations/{conversation.id}/runs/{run.id}"
            response = await client.get(f"/api/v1/runs/{run.id}")
            assert response.status_code == 200 and response.json()["id"] == run.id
            assert response.json() == (await client.get(legacy)).json()
            async with asyncio.TaskGroup() as group:
                full = group.create_task(client.get(route))
                resumed = group.create_task(client.get(f"{legacy}/events", headers={"Last-Event-ID": first["sse_id"]}))
                async with asyncio.timeout(10):
                    while await subscriber_count(root) != 2:
                        await asyncio.sleep(0.02)
                viewer = authenticated_principal_fixture(user_id="shared-viewer", tenant_name=processing_tenant)
                db = await get_database()
                grant = await ConversationGrantStore(db).upsert_conversation_grant(
                    ConversationGrantData(
                        conversation_id=conversation.id,
                        grantee_type="user",
                        grantee_id=viewer.user_id,
                        access_level="viewer",
                        grant_source="direct_share",
                    )
                )
                app.dependency_overrides[conversations.get_conversation_principal] = lambda: viewer
                app.dependency_overrides[resolve_conversation_principal] = lambda: viewer
                shared = group.create_task(client.get(route, headers={"Last-Event-ID": first["sse_id"]}))
                async with asyncio.timeout(10):
                    while await subscriber_count(root) != 3:
                        await asyncio.sleep(0.02)
                assert grant.id is not None and await ConversationGrantStore(db).revoke_conversation_grant(
                    conversation.id, grant.id
                )
                await relay.publish(Event.delta(call_id=root, root_call_id=root, content="reply", seq=40))
                await relay.finish()
            assert shared.result().status_code == 200
            assert not any(line.startswith("data:") for line in shared.result().text.splitlines())
            app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal
            app.dependency_overrides[resolve_conversation_principal] = lambda: principal
            responses = [full.result(), resumed.result()]
            for response in responses:
                assert response.status_code == 200, response.text
                assert "private_phase" not in response.text
            frames = [
                [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                for response in responses
            ]
            from agentflow_core.streaming.run_contract import RunStreamEvent

            for frame in frames[0]:
                assert RunStreamEvent.model_validate(frame).model_dump(mode="json", exclude_unset=True) == frame
            assert frames[0] == [first, *frames[1]]
            assert all(row["run_id"] == run.id and row["conversation_id"] == conversation.id for row in frames[0])
            assert [(row["content"], row["seq"], row["event_seq"], row["sse_id"]) for row in frames[1]] == [
                ("reply", 40, 3, f"{root}:3")
            ]
            assert f"id: {root}:3\n" in resumed.result().text
            assert await subscriber_count(root) == 0
            assert (await client.get(route, params={"after": "another-root:2"})).status_code == 400
            assert (await client.get(route, params={"after": f"{root}:999"})).status_code == 400
            await redis.xtrim(journal.key, maxlen=2, approximate=False)
            assert (await client.get(route)).status_code == 410
            retained = await client.get(route, params={"after": first["sse_id"]})
            assert retained.status_code == 200 and retained.text == resumed.result().text
            stranger = authenticated_principal_fixture(user_id="other-user", tenant_name=processing_tenant)
            app.dependency_overrides[conversations.get_conversation_principal] = lambda: stranger
            app.dependency_overrides[resolve_conversation_principal] = lambda: stranger
            assert (await client.get(route)).status_code in {403, 404}
    finally:
        await redis.delete(journal.key)
        await close_shared_redis()


@pytest.mark.integration
async def test_concurrent_progress_from_one_producer_keeps_a_single_replay_sequence(processing_tenant, monkeypatch):
    url = require_env("BUDGET_TEST_REDIS_URL", "the run event journal is replayed from a disposable Redis")
    monkeypatch.setattr(settings.settings, "REDIS_URL", url)
    await close_shared_redis()
    redis = await get_shared_redis()
    root = f"concurrent_{uuid4().hex}"
    journal = RunEventJournal(redis, processing_tenant, f"conversation_{uuid4().hex}", root)
    try:
        await journal.start()
        published = await asyncio.gather(
            *(
                journal.publish(
                    Event.delta(call_id=root, root_call_id=root, content=str(index), seq=index),
                    include_trace_phases=False,
                )
                for index in range(32)
            )
        )
        await journal.finish()
        retained = [json.loads(fields["frame"]) for _, fields in await redis.xrange(journal.key) if "frame" in fields]
        assert retained == published
        assert [row["sse_id"] for row in retained] == [f"{root}:{index}" for index in range(2, 34)]
        assert [row["content"] for row in retained] == [str(index) for index in range(32)]
        assert await journal.check_cursor(34) is True
    finally:
        await redis.delete(journal.key)
        await close_shared_redis()
