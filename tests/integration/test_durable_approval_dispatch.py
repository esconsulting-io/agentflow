"""A parked background approval survives losing its worker and Redis process before a human decides."""

import asyncio
import functools
import json
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fastapi import FastAPI
import httpx
import pytest
from redis.asyncio import Redis
import sqlalchemy as sa

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.app.endpoints import approval as approval_api
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.batch.job_store import fail_queued_job_if_generation, get_status, parse_job_metadata
from agentflow_core.cancellation import active_calls
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.config import settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.migration_models import ToolModel
from agentflow_core.execution import dispatch_wait_queries
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.approval_models import (
    ApprovalDecisionOutcome,
    ApprovalPermissionError,
    ApprovalStatus,
    RequiredApproval,
)
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.tools import approval_manager
from agentflow_core.tools.approval_manager import get_approval_manager, queue_resolved_dispatch_waits
from agentflow_core.tools.runtime_context import ToolRuntimeContext, ToolRuntimeSnapshot
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.redis_pool import close_shared_redis
from agentflow_core.workers.background_execution import process_tool_job
from agentflow_core.workers.batch_capacity import BatchJobBackgroundCapacity
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.prerequisites import require_binary
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@functools.cache
def _redis_directory() -> tempfile.TemporaryDirectory:
    """One per pytest process: child processes that start with the same REDIS_URL can share their imports."""
    return tempfile.TemporaryDirectory(prefix="approval-", dir="/tmp")


@pytest.fixture
async def restartable_redis(monkeypatch, tmp_path):
    binary = require_binary("redis-server", "the restart proof kills and restarts a disposable Redis process")
    socket = Path(_redis_directory().name) / "redis.sock"
    url = f"unix://{socket}"
    process = None

    async def restart():
        nonlocal process
        await close_shared_redis()
        if process is not None:
            process.terminate()
            await asyncio.to_thread(process.wait, timeout=5)
        process = subprocess.Popen(
            [binary, "--port", "0", "--unixsocket", str(socket), "--save", "", "--appendonly", "no"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        async with Redis.from_url(url) as client:
            async with asyncio.timeout(5):
                while True:
                    if process.poll() is not None:
                        raise RuntimeError("Disposable Redis exited before accepting connections")
                    try:
                        if await client.ping():
                            break
                    except (ConnectionError, OSError):
                        pass
                    except Exception as exc:
                        from redis.exceptions import ConnectionError as RedisConnectionError

                        if not isinstance(exc, RedisConnectionError):
                            raise
                    await asyncio.sleep(0.02)

    monkeypatch.setattr(settings.settings, "REDIS_URL", url)
    monkeypatch.setenv("REDIS_URL", url)
    try:
        await restart()
        yield restart
    finally:
        await close_shared_redis()
        if process is not None:
            if process.poll() is None:
                process.terminate()
            await asyncio.to_thread(process.wait, timeout=5)


async def _dispatch(monkeypatch, tenant, *, with_evidence=False):
    # This journey owns approval dispatch through its terminal tool receipt.
    # Keep the real root-notice outbox intent; its separate root model turn is
    # qualified by the background-completion journeys.
    monkeypatch.setattr("agentflow_core.workers.background_execution.schedule_outbox_apply", lambda *_args: None)
    configure_test_internal_proxy(monkeypatch)
    monkeypatch.setattr(settings.settings, "AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED", True)
    principal = set_full_context_fixture(None, tenant, canonical_test_user_id(f"approval-owner-{uuid4().hex}"))
    executed = []

    async def approved_send(body: str, *, runtime: ToolRuntimeContext):
        if with_evidence:
            assert runtime.execution.approved_evidence is not None
            assert runtime.execution.approved_evidence.value == {"snapshot": "v1"}
        executed.append((body, runtime.execution.user_approved))
        return {"sent": body}

    tool = Tool(
        name=f"approved_send_{uuid4().hex[:8]}",
        description="Send after approval",
        func=approved_send,
        auth="service",
        supports_async=True,
        approval_config=ApprovalConfig(timeout_seconds=None),
    )
    if with_evidence:

        async def preview(_arguments, _runtime):
            return RequiredApproval(preview={"target": "recipient"}, server_evidence={"snapshot": "v1"})

        tool.pre_approval_check = preview
    agent = Agent(name="DurableApprovalAgent")
    agent.register_tool(tool)
    agent_id = f"approval_agent_{uuid4().hex}"
    database = await get_database()
    await AgentCatalogStore(database).create_agent(AgentConfig(id=agent_id, name=agent_id, is_system_agent=False))
    async with database.async_session_factory() as session:
        session.add(
            ToolModel(
                is_public=True,
                id=UUID(str(tool.id)),
                name=tool.name,
                source="system",
                available=True,
                configuration={"auth": "service", "supports_async": True},
            )
        )
        await session.commit()
    await AgentCatalogStore(database).assign_tool_to_agent(agent_id, str(tool.id))
    conversation = await ConversationService.create_conversation(
        title="durable approval", owner_user_id=principal.user_id, agent_id=agent_id
    )
    context = ExecutionContext(
        call_id=f"root_{uuid4().hex}",
        root_call_id=None,
        conversation_id=conversation.id,
        message_id=f"message_{uuid4().hex}",
        conversation_history=[],
        user_id=principal.user_id,
    )
    call_id = f"call_{uuid4().hex}"
    executor = ToolExecutor(
        tool_manager=agent.tool_manager, memory_manager=agent.memory_manager, agent_name=agent.name, agent_id=agent_id
    )
    async with standalone_conversation_writer(
        conversation_id=conversation.id,
        call_id=context.call_id,
        parent_call_id=None,
        user_id=principal.user_id,
        message_id=context.message_id,
        agent_id=agent_id,
    ) as run:
        assert run is not None
        with bind_response_root(context.call_id):
            async for _ in executor.execute(
                tool_calls=[
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": tool.name,
                            "arguments": json.dumps({"body": "original", "blocking": False}),
                        },
                    }
                ],
                context=context,
                content="",
                request_context=RuntimeContext(memory_enabled=False, interactive_client=True),
            ):
                pass
            assert await settle_conversation_run(run_id=run.id, status="completed") is None
    [task] = context.get_custom_metrics()["background_tasks"]
    return principal, tool, conversation.id, call_id, task["task_id"], executed


async def _run_worker(tool, job_id, tenant):
    job = await get_status(job_id)
    config = parse_job_metadata(job)["config"]
    async with get_async_session() as session:
        generation = await session.scalar(
            sa.text("SELECT claim_generation FROM batch_jobs WHERE id=:id"), {"id": job_id}
        )
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant=tenant, background_capacity=capacity)
    assert worker._dispatch_background_job(
        job_id=job_id,
        operation="tool_async",
        claim_generation=generation,
        awaitable_factory=lambda: process_tool_job(
            job_id=job_id,
            tool_obj=tool,
            raw_args=config["raw_args"],
            tool_call_id=config["tool_call_id"],
            tool_name=config["tool_name"],
            conversation_id=config["conversation_id"],
            message_id=config["message_id"],
            parent_call_id=config["parent_call_id"],
            root_call_id=config["root_call_id"],
            runtime_snapshot=ToolRuntimeSnapshot.from_payload(config["tool_runtime"]),
        ),
    )
    try:
        await asyncio.wait_for(asyncio.gather(*worker._async_job_tasks.values()), timeout=30)
    finally:
        await worker.shutdown_background_tasks()
    assert capacity.active_count == 0
    assert job_id not in active_calls.calls


@pytest.mark.parametrize("decision", ["approved", "denied"])
@pytest.mark.parametrize("with_evidence", [False, True])
async def test_parked_approval_survives_worker_and_redis_restart(
    monkeypatch, processing_tenant, restartable_redis, decision, with_evidence
):
    principal, tool, cid, call_id, job_id, executed = await _dispatch(
        monkeypatch, processing_tenant, with_evidence=with_evidence
    )
    get_approval_manager.cache_clear()
    await _run_worker(tool, job_id, processing_tenant)
    [request] = await ArtifactService.list_approval_requests(cid)
    assert request.dispatch_wait_job_id == job_id and request.call_id == call_id
    parked = await get_status(job_id)
    assert parked["status"] == "queued" and parked["lease_expires_at"] is None
    assert executed == []
    assert get_approval_manager().response_futures == {}
    assert not get_approval_manager().pending_requests
    assert await get_approval_manager().cleanup_orphaned_requests() == 0

    # There is no surviving coroutine or approval lease. Redis starts empty,
    # and both the approval API and worker are fresh instances.
    await restartable_redis()
    get_approval_manager.cache_clear()
    reloaded_tool = Tool(
        name=tool.name,
        description=tool.description,
        func=tool.func,
        auth="service",
        supports_async=True,
        # A changed live policy cannot waive the already-persisted gate.
        approval_config=None,
    )
    reloaded_tool.pre_approval_check = tool.pre_approval_check
    assert reloaded_tool.id != tool.id
    app = FastAPI()
    app.include_router(approval_api.router)
    app.dependency_overrides[approval_api.get_current_user] = lambda: principal
    lose_queue_write = decision == "approved" and not with_evidence
    with monkeypatch.context() as decision_commit:
        if lose_queue_write:
            decision_commit.setattr(approval_manager, "queue_resolved_dispatch_waits", AsyncMock(return_value=0))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://approval") as client:
            response = await client.post(
                f"/approvals/{request.id}/respond",
                json={
                    "status": decision,
                    "modified_arguments": {"body": "approved edit"}
                    if decision == "approved" and not with_evidence
                    else None,
                },
            )
    assert response.status_code == 200, response.text
    durable = await ArtifactService.get_approval_response(request.id)
    assert durable.status == ApprovalStatus(decision)
    if lose_queue_write:
        assert await queue_resolved_dispatch_waits(approval_id=request.id) == 1
    await _run_worker(reloaded_tool, job_id, processing_tenant)
    expected_body = "original" if with_evidence else "approved edit"
    assert executed == ([(expected_body, True)] if decision == "approved" else [])
    final = await get_status(job_id)
    assert final["status"] == "completed"
    [saved] = await ArtifactService.list_approval_requests(cid)
    assert saved.id == request.id
    part = await ConversationService.get_conversation_part(build_execution_part_id(cid, call_id))
    assert part.call_id == call_id
    if decision == "denied":
        result_part = await ConversationService.get_conversation_part(build_execution_response_part_id(part.id))
        assert result_part.output_data["executed"] is False
        assert result_part.output_data["terminal_outcome"] == "approval_denied"
    assert await queue_resolved_dispatch_waits() == 0


async def test_a_decision_cannot_commit_after_its_dispatch_loses_authority(monkeypatch, processing_tenant):
    principal, tool, cid, _call, job_id, executed = await _dispatch(monkeypatch, processing_tenant)
    await _run_worker(tool, job_id, processing_tenant)
    [request] = await ArtifactService.list_approval_requests(cid)
    manager = get_approval_manager()
    with pytest.raises(ApprovalPermissionError):
        await manager.respond_to_approval(
            request.id, ApprovalStatus.APPROVED, canonical_test_user_id("a-different-approver")
        )
    observe = dispatch_wait_queries.dispatch_wait_is_active

    async def fail_after_active_read(current, **kwargs):
        active = await observe(current, **kwargs)
        assert active is True
        async with get_async_session() as session:
            generation = await session.scalar(
                sa.text("SELECT claim_generation FROM batch_jobs WHERE id=:id"), {"id": job_id}
            )
        assert await fail_queued_job_if_generation(job_id=job_id, claim_generation=generation, error="dispatch retired")
        return active

    with monkeypatch.context() as race:
        race.setattr(dispatch_wait_queries, "dispatch_wait_is_active", fail_after_active_read)
        assert (
            await manager.respond_to_approval(request.id, ApprovalStatus.APPROVED, principal.user_id)
            == ApprovalDecisionOutcome.REJECTED
        )
    assert await ArtifactService.get_approval_response(request.id) is None
    assert await manager.cleanup_orphaned_requests() == 1
    assert (await ArtifactService.get_approval_response(request.id)).status == ApprovalStatus.ORPHANED
    assert (await get_status(job_id))["status"] == "failed"
    assert executed == []
    assert await queue_resolved_dispatch_waits() == 0
