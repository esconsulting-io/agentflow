"""An approved root successor cannot race or revive its drained original writer."""

import asyncio
from datetime import datetime, timezone
import json
import os
import time
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
from redis.exceptions import ResponseError
import sqlalchemy as sa

from agentflow_core.app.endpoints import conversations, runs
from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.batch.job_store import create_job_in_session, mark_processing
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.chat_runs.agent_chat_runtime import start_conversation_run
from agentflow_core.config import settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.job_control.job_claim import job_claim_scope
from agentflow_core.database.job_control.root_turn_authority import RootTurnLease
from agentflow_core.database.migration_models import ApprovalDispatchWait, ForegroundApprovalCheckpoint
from agentflow_core.database.response_write_fences import RUN_WRITER_KEY
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.detached_run_state import subscriber_count
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.root_turn_leases import acquire_root_turn, release_root_turn
from agentflow_core.execution.writer_handoffs import park_root_writer_for_approval_in_session
from agentflow_core.execution_contract import HANDLER_RECORD_AGENT_TEXT_SEGMENT, RootTurnAuthorityLost
from agentflow_core.job_admission import JobMetadata
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.approval_models import ApprovalPermissionError, ApprovalRequest, ApprovalStatus
from agentflow_core.models.executable import Event
from agentflow_core.outbox_service import _apply_with_claim, enqueue_outbox, enqueue_outbox_and_apply
from agentflow_core.streaming.run_event_journal import RunEventJournal
from agentflow_core.tools.approval_manager import dispatch_request_payload, get_approval_manager
from agentflow_core.utils.redis_pool import close_shared_redis, get_shared_redis
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


OWNER = canonical_test_user_id("foreground-approval-handoff-owner")


@pytest.fixture
async def handoff_conversation(processing_tenant):
    set_full_context_fixture(None, processing_tenant, OWNER)
    database = await get_database()
    agent_id = f"approval-handoff-agent-{uuid4().hex}"
    await AgentCatalogStore(database).create_agent(AgentConfig(id=agent_id, name=agent_id, is_system_agent=False))
    created = await ConversationService.create_conversation(owner_user_id=OWNER, agent_id=agent_id)
    try:
        yield created
    finally:
        async with get_async_session() as session, session.begin():
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE created_by_user_id=:id"), {"id": OWNER})
        await ConversationStore(database).delete_conversation(created.id)
        await AgentCatalogStore(database).delete_agent(agent_id)


async def _start_run(handoff_conversation):
    return await start_conversation_run(
        conversation_id=handoff_conversation.id,
        message_id=f"approval-message-{uuid4().hex}",
        root_call_id=f"approval-root-{uuid4().hex}",
        user_id=OWNER,
        agent_id=handoff_conversation.agent_id,
        stream=False,
        origin_type="user_chat",
        execution_kind="foreground",
    )


@pytest.fixture
async def journal_client(handoff_conversation, processing_tenant, monkeypatch):
    monkeypatch.setattr(settings.settings, "REDIS_URL", os.environ["BUDGET_TEST_REDIS_URL"])
    await close_shared_redis()
    redis = await get_shared_redis()
    assert redis is not None
    principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=processing_tenant)
    app = FastAPI()
    app.include_router(runs.router, prefix="/api/v1")
    app.include_router(conversations.router, prefix="/api/v1")
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal
    app.dependency_overrides[resolve_conversation_principal] = lambda: principal
    reads, keys = [], []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://approval.test") as client:
        try:
            yield redis, client, reads, keys
        finally:
            for task in reads:
                task.cancel()
            await asyncio.gather(*reads, return_exceptions=True)
            if keys:
                await redis.delete(*keys)
            await close_shared_redis()


async def test_approved_successor_drains_original_intents_and_never_revives_the_old_writer(
    handoff_conversation, journal_client
):
    redis, client, reads, keys = journal_client
    run_id = await _start_run(handoff_conversation)
    grant = await acquire_root_turn(handoff_conversation.id, "original-producer", run_id=run_id)
    assert grant is not None and grant.root_call_id is not None
    lease = RootTurnLease(grant.authority, time.monotonic() + 60, run_id=run_id, root_call_id=grant.root_call_id)
    journal = RunEventJournal(redis, grant.authority.tenant_name, handoff_conversation.id, grant.root_call_id)
    keys.append(journal.key)
    with bind_root_turn(lease):
        await journal.start()
        first = await journal.publish(
            Event.delta(call_id=grant.root_call_id, root_call_id=grant.root_call_id, content="Waiting.", seq=1),
            include_trace_phases=False,
        )
    assert first is not None
    route = f"/api/v1/runs/{run_id}/events"
    connected = asyncio.create_task(client.get(route))
    reads.append(connected)
    async with asyncio.timeout(5):
        while await subscriber_count(grant.root_call_id) != 1:
            await asyncio.sleep(0.01)
    request = ApprovalRequest(
        tool_id="handoff-tool",
        tool_name="handoff-tool",
        arguments={"recipient": "accepted"},
        conversation_id=handoff_conversation.id,
        call_id=grant.root_call_id,
        user_id=OWNER,
        timeout_seconds=None,
    )
    job_id = f"foreground_approval_{uuid4().hex}"
    request.dispatch_wait_job_id = job_id
    payload = {
        "conversation_id": handoff_conversation.id,
        "call_id": grant.root_call_id,
        "parent_call_id": None,
        "root_call_id": grant.root_call_id,
        "content": "The request was made before parking.",
        "seq": 1,
        "part_id": f"approval_preamble_{uuid4().hex}",
        "phase": "intermediate",
    }
    with bind_root_turn(lease):
        outbox_id = await enqueue_outbox(HANDLER_RECORD_AGENT_TEXT_SEGMENT, payload, apply_inline=False)
        async with get_async_session() as session, session.begin():
            run = await ConversationService.get_run(run_id)
            assert run is not None
            await create_job_in_session(
                session,
                job_id=job_id,
                user_id=OWNER,
                items=[],
                metadata=JobMetadata(
                    operation="foreground_approval",
                    config={
                        "conversation_id": handoff_conversation.id,
                        "run_id": run_id,
                        "root_call_id": grant.root_call_id,
                        "tool_call_id": request.call_id,
                        "approval_wait_id": request.id,
                    },
                ),
                run_after=datetime.max.replace(tzinfo=timezone.utc),
            )
            session.add(
                ApprovalDispatchWait(
                    job_id=job_id,
                    approval_id=request.id,
                    request=dispatch_request_payload(request),
                    protocol="foreground_v1",
                    root_call_id=grant.root_call_id,
                )
            )
            await session.flush()
            session.add(
                ForegroundApprovalCheckpoint(
                    job_id=job_id,
                    run_id=run_id,
                    checkpoint={"version": 1, "kind": "direct_tool", "request_part_id": "accepted-request"},
                    original_writer=run.metadata[RUN_WRITER_KEY],
                )
            )
            await session.flush()
            await park_root_writer_for_approval_in_session(session, job_id)
        await journal.suspend()
        with pytest.raises(RootTurnAuthorityLost):
            await enqueue_outbox(HANDLER_RECORD_AGENT_TEXT_SEGMENT, {**payload, "part_id": "delayed-old-write"})
    await release_root_turn(grant.authority)
    await journal.finish()  # Closing the old HTTP producer is not finishing the root run.
    reconnect = asyncio.create_task(client.get(route, headers={"Last-Event-ID": first["sse_id"]}))
    reads.append(reconnect)
    async with asyncio.timeout(5):
        while await subscriber_count(grant.root_call_id) != 2:
            await asyncio.sleep(0.01)
    assert await ArtifactService.create_approval_artifact(request) is not None
    manager = get_approval_manager()
    with pytest.raises(ApprovalPermissionError):
        await manager.respond_to_approval(request.id, ApprovalStatus.APPROVED, approver_id="someone-else")
    await manager.respond_to_approval(request.id, ApprovalStatus.APPROVED, approver_id=OWNER)
    claim = await mark_processing(job_id)
    assert claim is not None
    with job_claim_scope(claim), pytest.raises(BackgroundTurnDeferred, match="draining"):
        await acquire_root_turn(
            handoff_conversation.id, "blocked-successor", run_id=run_id, approval_resume_job_id=job_id
        )
    # Saved intent replay has no live old lease and cannot issue any new intent.
    await _apply_with_claim(outbox_id, HANDLER_RECORD_AGENT_TEXT_SEGMENT, payload)
    preamble = await ConversationService.get_conversation_part(
        payload["part_id"], conversation_id=handoff_conversation.id
    )
    assert preamble is not None and preamble.content == payload["content"]
    with job_claim_scope(claim):
        successor = await acquire_root_turn(
            handoff_conversation.id, "approved-successor", run_id=run_id, approval_resume_job_id=job_id
        )
    assert successor is not None and successor.authority.generation > grant.authority.generation
    with bind_root_turn(lease), pytest.raises(RootTurnAuthorityLost):
        await enqueue_outbox(HANDLER_RECORD_AGENT_TEXT_SEGMENT, {**payload, "part_id": "old-after-resume"})
    next_lease = RootTurnLease(
        successor.authority, time.monotonic() + 60, run_id=run_id, root_call_id=successor.root_call_id
    )
    resumed_payload = {**payload, "part_id": "approved-successor-output", "content": "Resumed once.", "seq": 2}
    with job_claim_scope(claim), bind_root_turn(next_lease):
        await enqueue_outbox_and_apply(HANDLER_RECORD_AGENT_TEXT_SEGMENT, resumed_payload)
        continued = RunEventJournal(redis, grant.authority.tenant_name, handoff_conversation.id, grant.root_call_id)
        await continued.resume(previous_generation=grant.authority.generation)
        competitor = RunEventJournal(redis, grant.authority.tenant_name, handoff_conversation.id, grant.root_call_id)
        with pytest.raises(ResponseError, match="matching parked producer"):
            await competitor.resume(previous_generation=grant.authority.generation)
        with pytest.raises(ResponseError, match="replaced or closed"):
            await journal.publish(
                Event.delta(call_id=grant.root_call_id, root_call_id=grant.root_call_id, content="Stale.", seq=3),
                include_trace_phases=False,
            )
        await journal.finish()  # The displaced old consumer cannot seal its successor's journal.
        await continued.publish(
            Event.delta(call_id=grant.root_call_id, root_call_id=grant.root_call_id, content="Resumed once.", seq=2),
            include_trace_phases=False,
        )
        await ConversationService.finalize_run(run_id, status="completed")
        await continued.finish()
    async with asyncio.timeout(5):
        responses = await asyncio.gather(connected, reconnect)
    frames = [
        [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        for response in responses
    ]
    assert [response.status_code for response in responses] == [200, 200]
    assert [row["content"] for row in frames[0]] == ["Waiting.", "Resumed once."]
    assert [row["content"] for row in frames[1]] == ["Resumed once."]
    assert [row["sse_id"] for row in frames[0]] == [f"{grant.root_call_id}:2", f"{grant.root_call_id}:5"]
    assert frames[0][1] == frames[1][0]
    await redis.delete(journal.key)
    assert (await client.get(route)).status_code == 410
    snapshot = await client.get(f"/api/v1/conversations/{handoff_conversation.id}/stream")
    assert snapshot.status_code == 200
    assert "Resumed once." in snapshot.text
    resumed = await ConversationService.get_conversation_part(
        resumed_payload["part_id"], conversation_id=handoff_conversation.id
    )
    assert resumed is not None and resumed.content == "Resumed once."
    await release_root_turn(successor.authority)
    with job_claim_scope(claim), pytest.raises(RootTurnAuthorityLost, match="unstarted parked successor"):
        await acquire_root_turn(
            handoff_conversation.id, "duplicate-resume", run_id=run_id, approval_resume_job_id=job_id
        )
    async with get_async_session() as session:
        saved = await session.get(ForegroundApprovalCheckpoint, job_id)
        assert saved is not None and saved.started_at is not None and saved.parked_at is not None
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM conversation_parts WHERE conversation_id=:id AND content=:content"),
                {"id": handoff_conversation.id, "content": payload["content"]},
            )
            == 1
        )
