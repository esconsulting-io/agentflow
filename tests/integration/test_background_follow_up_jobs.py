"""A committed child result survives lost dispatch without repeating child work.

The completed child's rows are explicitly historical setup. Follow-up delivery
uses the actual worker, root admission and generated persistence owners.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store, outbox_service
from agentflow_core.agents.agent import Agent
from agentflow_core.app.endpoints.batches import router as batch_router
from agentflow_core.app.endpoints.cancellation import router as cancellation_router
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.batch.async_job_recovery import recover_stale_async_jobs
from agentflow_core.batch.job_store import create_job, get_pending_jobs, get_status
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import Agent as AgentRow, Conversation, ToolModel
from agentflow_core.database.outbox_contract import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from agentflow_core.job_admission import JobMetadata
from agentflow_core.outbox_service import drain_outbox, enqueue_outbox
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.fixtures.agent_assignments import replace_agent_tools
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def completion(processing_tenant, processing_tool_catalog, monkeypatch, request):
    # The snapshot carries skills, so the follow-up run requires the catalog's ``load_skill``.
    suffix = uuid4().hex
    agent_id, conversation_id, child_id = f"agent_{suffix}", f"conv_{suffix}", f"child_{suffix}"
    user_id = canonical_test_user_id(f"auth0|{suffix}")
    agent_ids = [agent_id]
    tool_ids = []
    operation = getattr(request, "param", "tool_async")
    runtime_field = "tool_runtime" if operation == "tool_async" else "request_context"
    runtime_payload = {"skills": ["report"]}
    if operation == "sub_agent_async":
        runtime_payload.update(
            agent_invocation_mode="delegated",
            goal_mode_active=True,
            goal_unattended=True,
            goal_autonomy="autonomous",
            tool_approval_policies={"never": ["send_email"]},
            prepared_runtime_prompt_block_names=["stale"],
            runtime_prompt_blocks={"stale": "stale background prompt"},
        )
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(AgentRow(id=agent_id, name=f"FollowUp{suffix}"))
        await session.flush()
        session.add(
            Conversation(
                id=conversation_id, origin_type="user_chat", agent_id=agent_id, owner_user_id=user_id, extra_metadata={}
            )
        )
        await session.commit()
    await create_job(
        child_id,
        user_id,
        [],
        JobMetadata(
            operation=operation,
            config={
                "agent_id": agent_id,
                "conversation_id": conversation_id,
                "tool_call_id": f"call_{suffix}",
                "tool_name": "search_web",
                "parent_call_id": f"root_{suffix}",
                "root_call_id": f"root_{suffix}",
                runtime_field: runtime_payload,
            },
            budget_context=tenant_budget_context(processing_tenant).model_dump(mode="json", by_alias=True),
            model_policy_overlay=None,
            runtime_scope_snapshot=None,
        ),
    )
    async with db.async_session_factory() as session:
        await session.execute(sa.text("UPDATE batch_jobs SET status='completed' WHERE id=:id"), {"id": child_id})
        await session.commit()

    # The completed child is pre-existing business history, not a current
    # producer/claim proof. Only the subsequent follow-up delivery executes live.
    seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=2)
    now = utc_now_aware()
    call_id, root_call_id = f"call_{suffix}", f"root_{suffix}"
    await insert_historical_conversation_parts(
        ConversationPartData(
            id=build_execution_part_id(conversation_id, call_id),
            conversation_id=conversation_id,
            part_type="tool_request" if operation == "tool_async" else "sub_agent_request",
            seq=seq,
            call_id=call_id,
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="search_web",
            input_data={},
            status="completed",
            started_at=now,
            completed_at=now,
            duration_ms=0,
        ),
        ConversationPartData(
            id=build_execution_response_part_id(build_execution_part_id(conversation_id, call_id)),
            conversation_id=conversation_id,
            part_type="tool_response" if operation == "tool_async" else "sub_agent_response",
            seq=seq + 1,
            call_id=call_id,
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="search_web",
            output_data={"ok": True},
            status="completed",
            started_at=now,
            completed_at=now,
            duration_ms=0,
        ),
    )

    # Exercise real root prompt preparation and persistence; replace only the model service.
    runs = []
    execution = SimpleNamespace(hook=None, preamble=None)

    class ControlledModel(MockLLMService):
        async def create_response(self, **kwargs):
            if execution.hook is not None:
                await execution.hook()
            return await super().create_response(**kwargs)

        async def create_stream(self, *args, **kwargs):
            if execution.preamble is not None and self.call_count == 0:
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content=execution.preamble), finish_reason=None)]
                )
            async for chunk in super().create_stream(*args, **kwargs):
                yield chunk

    model = ControlledModel(responses=["The completed result is ready."], tool_calls_responses=[[]])

    class RootAgent(Agent):
        async def run(self, **kwargs):
            runs.append(kwargs)
            async for event in super().run(**kwargs):
                yield event

    agent = RootAgent(name=f"FollowUp{suffix}", llm_service=model, max_turns=1)
    agent._db_agent_id = agent_id
    monkeypatch.setattr(
        "agentflow_core.agents.agent_factory.AgentFactory.create_from_db", AsyncMock(return_value=agent)
    )

    def drop_dispatch(coro, **_kwargs):
        coro.close()
        return asyncio.create_task(asyncio.sleep(0))

    monkeypatch.setattr(outbox_service, "fire_and_forget", drop_dispatch)
    payload = {
        "job_id": child_id,
        "conversation_id": conversation_id,
        "role": "tool" if operation == "tool_async" else "sub-agent",
        "tool_name": "search_web",
        "tool_call_id": f"call_{suffix}",
        "success": True,
        "result": {"ok": True},
        "trigger_type": "background_tool",
        "trigger_display": "Background tool completed",
    }
    yield SimpleNamespace(
        payload=payload,
        child_id=child_id,
        user_id=user_id,
        tenant=processing_tenant,
        agent_id=agent_id,
        agent_ids=agent_ids,
        tool_ids=tool_ids,
        conversation_id=conversation_id,
        runs=runs,
        execution=execution,
        model=model,
        agent=agent,
        db=db,
    )
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM persistence_outbox WHERE payload->>'job_id'=:id"), {"id": child_id})
        await session.execute(
            sa.text("DELETE FROM batch_jobs WHERE id=:id OR metadata->'config'->>'child_job_id'=:id"), {"id": child_id}
        )
        await session.execute(sa.text("DELETE FROM conversations WHERE id=:id"), {"id": conversation_id})
        await session.execute(sa.text("DELETE FROM agents WHERE id=ANY(CAST(:ids AS VARCHAR[]))"), {"ids": agent_ids})
        await session.execute(sa.text("DELETE FROM tools WHERE id=ANY(CAST(:ids AS UUID[]))"), {"ids": tool_ids})
        await session.commit()


async def follow_up_rows(completion):
    async with completion.db.async_session_factory() as session:
        return [
            dict(row)
            for row in (
                await session.execute(
                    sa.text("SELECT * FROM batch_jobs WHERE metadata->'config'->>'child_job_id'=:id"),
                    {"id": completion.child_id},
                )
            ).mappings()
        ]


@pytest.mark.parametrize("completion", ["tool_async", "sub_agent_async"], indirect=True)
async def test_lost_dispatch_is_polled_and_duplicate_completion_does_not_repeat_root_or_child(completion):
    from agentflow_core.execution.root_turn import hold_root_turn

    async with hold_root_turn(tenant_id=completion.tenant, conversation_id=completion.conversation_id):
        for _ in range(2):
            await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, completion.payload, apply_inline=False)
            assert await asyncio.wait_for(drain_outbox(limit=1), timeout=5) == 1
    assert completion.runs == []
    rows = await follow_up_rows(completion)
    assert len(rows) == 1
    assert rows[0]["status"] == "queued"
    assert rows[0]["created_by_user_id"] is None
    assert rows[0]["metadata"]["config"]["user_id"] == completion.user_id
    assert rows[0]["metadata"]["config"]["agent_id"] == completion.agent_id
    async with completion.db.async_session_factory() as session:
        assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
    worker = BatchJobWorker(tenant=completion.tenant)
    pending = await get_pending_jobs(include_request_payload=False)
    job = next(job for job in pending if job["id"] == rows[0]["id"])
    await worker._process_job(job)
    await asyncio.gather(*worker._async_job_tasks.values())
    assert (await get_status(rows[0]["id"]))["status"] == "completed"
    assert len(completion.runs) == 1
    assert completion.runs[0]["request_context"].skills == ["report"]
    assert completion.runs[0]["request_context"].goal_mode_active is False
    assert completion.runs[0]["request_context"].tool_approval_policies is None
    assert "stale background prompt" not in str(completion.model.calls_made[0]["messages"])
    await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, completion.payload, apply_inline=False)
    assert await drain_outbox(limit=1) == 1
    assert (await follow_up_rows(completion))[0]["status"] == "completed"
    assert (await get_status(completion.child_id))["status"] == "completed"
    async with completion.db.async_session_factory() as session:
        parts = (
            await session.execute(
                sa.text(
                    "SELECT id, part_type, content FROM conversation_parts WHERE conversation_id=:id "
                    "AND part_type IN ('user','agent_text') ORDER BY seq"
                ),
                {"id": completion.conversation_id},
            )
        ).all()
    assert [part.part_type for part in parts] == ["user", "agent_text"]
    assert parts[0].id == f"msg_bg_{completion.child_id}"
    assert parts[-1].content == "The completed result is ready."
    assert completion.runs[0]["user_id"] == completion.user_id


async def test_failed_handoff_rolls_back_job_and_retains_outbox_intent(completion, monkeypatch):
    handler = outbox_service._handlers[HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP]

    async def fail_after_insert(payload, *, session):
        await handler(payload, session=session)
        raise RuntimeError("handoff interrupted")

    monkeypatch.setitem(outbox_service._handlers, HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, fail_after_insert)
    outbox_id = await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, completion.payload, apply_inline=False)
    assert await drain_outbox(limit=1) == 0
    assert await follow_up_rows(completion) == []
    async with completion.db.async_session_factory() as session:
        row = (
            await session.execute(
                sa.text("SELECT attempts,state,last_error FROM persistence_outbox WHERE id=CAST(:id AS uuid)"),
                {"id": outbox_id},
            )
        ).one()
    assert row.attempts == 1
    assert (row.state, row.last_error) == ("pending", "handoff interrupted")
    assert completion.runs == []


async def deliver(completion, job):
    from agentflow_core.workers.agent_jobs import process_async_job
    from agentflow_core.workers.batch_worker import _request_payload_from_job

    metadata = job["metadata"]

    # The batch worker runs each job in its own task, created inside a poll bound to the job's tenant, so the job's
    # context teardown never reaches the poller (or the next attempt).
    async with tenant_context(completion.tenant):
        await asyncio.create_task(
            process_async_job(
                job["id"],
                request_payload=_request_payload_from_job({"request_payload": metadata["config"]}, metadata),
                tenant_id=completion.tenant,
                user_id=completion.user_id,
            )
        )


async def make_delivery(completion):
    await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, completion.payload, apply_inline=False)
    assert await drain_outbox(limit=1) == 1
    return (await follow_up_rows(completion))[0]


async def make_retry_due(completion, job):
    async with completion.db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET run_after=NOW()-INTERVAL '1 hour' WHERE id=:id"), {"id": job["id"]}
        )
        await session.commit()


async def test_post_commit_dispatch_delivers_without_waiting_for_worker_poll(completion, monkeypatch):
    from agentflow_core.utils.async_tasks import drain_background_tasks, fire_and_forget

    monkeypatch.setattr(outbox_service, "fire_and_forget", fire_and_forget)
    job = await make_delivery(completion)
    await drain_background_tasks()
    assert (await get_status(job["id"]))["status"] == "completed"
    assert len(completion.runs) == 1
    assert completion.runs[0]["user_id"] == completion.user_id
    assert (await get_status(completion.child_id))["status"] == "completed"


async def test_internal_delivery_cannot_be_listed_cancelled_or_deleted_by_its_execution_user(completion):
    job = await make_delivery(completion)
    app = FastAPI()
    app.include_router(batch_router, prefix="/api/v1")
    app.include_router(cancellation_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=completion.user_id, tenant_name=completion.tenant, token_scopes=[]
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/batches")
        assert response.status_code == 200
        assert [row["id"] for row in response.json()["jobs"]] == [completion.child_id]
        assert response.json()["total"] == 1
        for method, suffix in [("GET", ""), ("POST", "/cancel"), ("DELETE", "")]:
            response = await client.request(method, f"/api/v1/batches/{job['id']}{suffix}")
            assert response.status_code == 404
            assert response.json() == {"detail": "Job not found"}
        app.dependency_overrides[get_current_principal] = lambda: principal
        for user_id in [completion.user_id, canonical_test_user_id("auth0|other_delivery_user")]:
            principal = authenticated_principal_fixture(user_id=user_id, tenant_name=completion.tenant, token_scopes=[])
            response = await client.post(f"/api/v1/cancel/background-task/{job['id']}")
            assert response.status_code == 403
            assert response.json() == {"detail": "Background task does not belong to the current user."}
    assert (await get_status(job["id"]))["status"] == "queued"
    await deliver(completion, job)
    assert (await get_status(job["id"]))["status"] == "completed"
    assert completion.runs[0]["user_id"] == completion.user_id
    assert (await get_status(completion.child_id))["status"] == "completed"


async def test_root_changed_while_delivery_is_deferred_is_rejected_before_agent_execution(completion):
    from agentflow_core.execution.root_turn import hold_root_turn

    job = await make_delivery(completion)
    replacement_id = f"agent_{uuid4().hex}"
    completion.agent_ids.append(replacement_id)
    async with hold_root_turn(tenant_id=completion.tenant, conversation_id=completion.conversation_id):
        # A background delivery never waits behind another root turn: it defers without spending an attempt.
        await deliver(completion, job)
        deferred = (await follow_up_rows(completion))[0]
        assert (deferred["status"], deferred["failed_attempts"]) == ("queued", 0)
        async with completion.db.async_session_factory() as session:
            session.add(AgentRow(id=replacement_id, name=replacement_id))
            await session.flush()
            await session.execute(
                sa.text("UPDATE conversations SET agent_id=:agent WHERE id=:id"),
                {"agent": replacement_id, "id": completion.conversation_id},
            )
            await session.commit()
    await make_retry_due(completion, job)
    await deliver(completion, job)
    assert completion.runs == []
    assert (await get_status(job["id"]))["status"] == "queued"
    assert (await get_status(job["id"]))["error"] == "Background completion does not match its current source"
    assert (await get_status(completion.child_id))["status"] == "completed"


async def test_retry_after_completed_root_output_reuses_seed_without_running_the_agent_again(completion, monkeypatch):
    from agentflow_core.batch import internal_wake_jobs as jobs

    job = await make_delivery(completion)
    mark_completed = jobs.mark_completed
    calls = 0

    async def interrupt_once(ownership):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("worker interrupted after root output")
        return await mark_completed(ownership)

    monkeypatch.setattr(jobs, "mark_completed", interrupt_once)
    await deliver(completion, job)
    first = (await follow_up_rows(completion))[0]
    assert first["status"] == "queued"
    assert first["run_after"] is not None
    assert job["id"] not in {pending["id"] for pending in await get_pending_jobs()}
    monkeypatch.setattr(
        "agentflow_core.agents.goal_follow_up_context.GoalService.get_active_goal",
        AsyncMock(side_effect=RuntimeError("goal state unavailable after delivery")),
    )
    await make_retry_due(completion, job)
    await deliver(completion, job)
    assert (await get_status(job["id"]))["status"] == "completed"
    assert len(completion.runs) == 1
    async with completion.db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM conversation_parts WHERE conversation_id=:id AND part_type='agent_text'"),
                {"id": completion.conversation_id},
            )
            == 1
        )
    assert (await get_status(completion.child_id))["status"] == "completed"


async def test_retry_after_pre_tool_text_finishes_the_interrupted_root_turn(completion):
    completion.agent.config.max_turns = 3
    tool_name, tool_id = f"read_delivery_{uuid4().hex}", uuid4()
    completion.tool_ids.append(str(tool_id))
    async with completion.db.async_session_factory() as session:
        session.add(
            ToolModel(
                is_public=True,
                id=tool_id,
                name=tool_name,
                source="custom",
                function_code=f"export function {tool_name}() {{\n  return {{ state: 'complete' }};\n}}\n",
                configuration={"sandbox_mode": "sugarbun", "export_name": tool_name},
            )
        )
        await session.commit()
    await replace_agent_tools(completion.db, completion.agent_id, [str(tool_id)])
    tool_runs = []

    def read_delivery_state():
        tool_runs.append(True)
        return {"state": "complete"}

    completion.agent.register_tool(
        Tool(
            name=tool_name,
            description="Read the completed delivery state",
            func=read_delivery_state,
        )
    )
    completion.model.responses = ["The child finished; checking details.", "The completed result is ready."]
    completion.execution.preamble = completion.model.responses[0]
    completion.model.tool_calls_responses = [
        [
            SimpleNamespace(
                id="delivery_check",
                type="function",
                function=SimpleNamespace(name=tool_name, arguments="{}"),
            )
        ],
        [],
    ]

    async def fail_after_tool():
        if completion.model.call_count == 1:
            raise RuntimeError("provider interrupted after tool")

    completion.execution.hook = fail_after_tool
    job = await make_delivery(completion)
    await deliver(completion, job)
    assert tool_name in [tool["function"]["name"] for tool in completion.model.calls_made[0]["tools"]]
    failed_attempt = await get_status(job["id"])
    assert failed_attempt["status"] == "queued"
    assert failed_attempt["error"] == "We couldn't complete your request. Please try again."
    assert tool_runs == [True]
    await drain_outbox(limit=200)
    async with completion.db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM conversation_parts WHERE conversation_id=:id AND content=:text"),
                {"id": completion.conversation_id, "text": "The child finished; checking details."},
            )
            == 1
        )
    completion.execution.hook = None
    await make_retry_due(completion, job)
    await deliver(completion, job)
    assert (await get_status(job["id"]))["status"] == "completed"
    assert len(completion.runs) == 2
    assert (
        sum(
            completion.runs[1]["input"] in message["content"]
            for message in completion.model.calls_made[-1]["messages"]
            if message["role"] == "user"
        )
        == 1
    )
    async with completion.db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM conversation_parts WHERE conversation_id=:id AND content=:text"),
                {"id": completion.conversation_id, "text": "The completed result is ready."},
            )
            == 1
        )
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM conversation_parts WHERE conversation_id=:id AND part_type='user'"),
                {"id": completion.conversation_id},
            )
            == 1
        )
    assert (await get_status(completion.child_id))["status"] == "completed"


@pytest.mark.parametrize(
    "failure", ["model", "timeout", "goal_unavailable", "invalid_payload", "parent_lease", "root_identity"]
)
async def test_exhausted_delivery_is_failed_and_child_stays_completed(completion, failure, monkeypatch):
    job = await make_delivery(completion)
    cancelled_models = []

    async def fail_model():
        raise RuntimeError("provider unavailable")

    completion.execution.hook = fail_model
    if failure == "timeout":
        from agentflow_core.batch import internal_wake_jobs

        deadline = None

        def model_deadline(_seconds):
            nonlocal deadline
            deadline = asyncio.timeout(None)
            return deadline

        # Exercise the real timeout cancellation after the provider starts,
        # without putting database preparation on a one-second stopwatch.
        monkeypatch.setattr(internal_wake_jobs, "asyncio", SimpleNamespace(timeout=model_deadline))

        async def blocked_model():
            try:
                assert deadline is not None
                deadline.reschedule(asyncio.get_running_loop().time())
                await asyncio.Event().wait()
            finally:
                cancelled_models.append(True)

        completion.execution.hook = blocked_model
    elif failure == "goal_unavailable":
        monkeypatch.setattr(
            "agentflow_core.agents.goal_follow_up_context.GoalService.get_active_goal",
            AsyncMock(side_effect=RuntimeError("goal state unavailable")),
        )
    elif failure == "invalid_payload":
        job["metadata"]["config"]["completion"]["success"] = "true"
    elif failure == "parent_lease":
        job["metadata"]["config"]["request_context"]["root_turn_lease"] = {"generation": 1}
    elif failure == "root_identity":
        replacement_id = f"agent_{uuid4().hex}"
        completion.agent_ids.append(replacement_id)
        async with completion.db.async_session_factory() as session:
            session.add(AgentRow(id=replacement_id, name=replacement_id))
            await session.flush()
            await session.execute(
                sa.text("UPDATE conversations SET agent_id=:agent WHERE id=:id"),
                {"agent": replacement_id, "id": completion.conversation_id},
            )
            await session.commit()
    for attempt in range(3):
        await make_retry_due(completion, job)
        await deliver(completion, job)
        status = await get_status(job["id"])
        assert status["status"] == ("failed" if attempt == 2 else "queued")
    assert (await get_status(completion.child_id))["status"] == "completed"
    if failure == "model":
        assert len(completion.runs) == 3
    elif failure != "timeout":
        assert completion.runs == []
    if failure == "model":
        assert status["error"] == "We couldn't complete your request. Please try again."
    elif failure == "timeout":
        assert status["error"] == "Background follow-up timed out"
        assert cancelled_models == [True, True, True]
    elif failure == "goal_unavailable":
        assert status["error"] == "goal state unavailable"
    elif failure == "invalid_payload":
        assert "success" in status["error"]
    elif failure == "parent_lease":
        assert status["error"] == "Unexpected runtime context fields: root_turn_lease"
    else:
        assert status["error"] == "Background completion does not match its current source"
    async with completion.db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text(
                    "SELECT count(*) FROM conversation_parts WHERE conversation_id=:id "
                    "AND part_type='agent_text' AND status='completed'"
                ),
                {"id": completion.conversation_id},
            )
            == 0
        )


async def test_claim_loss_cancels_delivery_and_recovery_keeps_child_complete(completion, monkeypatch):
    from agentflow_core.batch import async_job_payloads, job_store

    job = await make_delivery(completion)
    started, cancelled = asyncio.Event(), asyncio.Event()
    heartbeat_waiting, allow_heartbeat = asyncio.Event(), asyncio.Event()
    refresh = job_store.refresh_processing_lease

    async def gated_refresh(ownership):
        heartbeat_waiting.set()
        await allow_heartbeat.wait()
        return await refresh(ownership)

    async def block_model():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    completion.execution.hook = block_model
    monkeypatch.setattr(async_job_payloads, "ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(job_store, "refresh_processing_lease", gated_refresh)
    task = asyncio.create_task(deliver(completion, job))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await asyncio.wait_for(heartbeat_waiting.wait(), timeout=5)
        async with completion.db.async_session_factory() as session:
            await session.execute(
                sa.text("UPDATE batch_jobs SET lease_expires_at=NOW()-INTERVAL '1 hour' WHERE id=:id"),
                {"id": job["id"]},
            )
            await session.commit()
        assert await recover_stale_async_jobs(tenant_id=completion.tenant) == 1
        allow_heartbeat.set()
        await asyncio.wait_for(task, timeout=5)
        assert cancelled.is_set()
        assert (await get_status(job["id"]))["status"] == "queued"
        completion.execution.hook = None
        await deliver(completion, job)
        assert (await get_status(job["id"]))["status"] == "completed"
        assert (await get_status(completion.child_id))["status"] == "completed"
        async with completion.db.async_session_factory() as session:
            assert (
                await session.scalar(
                    sa.text(
                        "SELECT count(*) FROM conversation_parts WHERE conversation_id=:id AND part_type='agent_text'"
                    ),
                    {"id": completion.conversation_id},
                )
                == 1
            )
    finally:
        allow_heartbeat.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("gone", ["conversation", "child", "malformed"])
async def test_undeliverable_completion_is_parked_for_operators_instead_of_retrying_forever(completion, gone):
    from agentflow_core.outbox_service import get_outbox_queue_depth

    if gone == "malformed":
        completion.payload["success"] = "true"
    outbox_id = await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, completion.payload, apply_inline=False)
    async with completion.db.async_session_factory() as session:
        if gone == "conversation":
            await session.execute(sa.text("DELETE FROM conversations WHERE id=:id"), {"id": completion.conversation_id})
        elif gone == "child":
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": completion.child_id})
        await session.commit()
    assert await drain_outbox(limit=1) == 0
    assert (await get_outbox_queue_depth())["terminal"] == 1
    assert await drain_outbox(limit=1) == 0
    assert await follow_up_rows(completion) == []
    assert completion.runs == []
    async with completion.db.async_session_factory() as session:
        row = (
            await session.execute(
                sa.text(
                    "SELECT attempts,state,last_error,next_retry_at FROM persistence_outbox WHERE id=CAST(:id AS uuid)"
                ),
                {"id": outbox_id},
            )
        ).one()
    assert row.attempts == 1
    assert row.state == "terminal"
    assert row.last_error.startswith("Invalid background completion:")
    assert row.next_retry_at.year == 9999
