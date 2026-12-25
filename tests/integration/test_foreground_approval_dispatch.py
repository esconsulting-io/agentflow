"""A parked direct tool survives losing Redis and its original HTTP/approval owners."""

import asyncio
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import FastAPI
import httpx
import pytest
import sqlalchemy as sa

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import (
    approval,
    conversations,
    direct_runs,  # noqa: F401 - register the actual direct route before including its router
    execution,
    runs,
    shared,
)
from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.app.job_runtimes import register_app_job_runtimes
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.batch.job_store import get_status
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.config import settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.migration_models import ToolModel
from agentflow_core.execution import dispatch_wait_queries
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import ToolRuntimeContext
from agentflow_core.tools.tool import Tool
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.fixtures.fast_child import create_fast_child
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration import (
    test_chat_turn_admission as admission_fixture,
    test_durable_approval_dispatch as approval_fixture,
)

chat = admission_fixture.chat
lease_released = admission_fixture.lease_released
restartable_redis = approval_fixture.restartable_redis
pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


@pytest.fixture
async def replay_reads():
    tasks = []
    try:
        yield tasks
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize(
    "outcome",
    [
        "resume",
        "cancel-race",
        "failed-job",
        "chat-resume",
        "chat-denied",
        "chat-interrupted",
        "chat-crash-prepared",
        "chat-crash-prepared-stop",
        "chat-crash-prepared-deadjob",
        "chat-crash-tool_complete",
        "chat-crash-tool_dispatching",
        "chat-crash-model_dispatching",
    ],
)
async def test_foreground_tool_resumes_the_same_approved_call_after_redis_restart(
    chat, restartable_redis, processing_tenant, monkeypatch, tmp_path, outcome, replay_reads, lease_released
):
    _original_client, agent_id, conversation_id = chat
    is_chat = outcome.startswith("chat-")
    crash_phase = outcome.removeprefix("chat-crash-") if outcome.startswith("chat-crash-") else None
    stop_after_crash = crash_phase == "prepared-stop"
    terminal_successor = crash_phase == "prepared-deadjob"
    if stop_after_crash or terminal_successor:
        crash_phase = "prepared"
    monkeypatch.setattr(settings.settings, "AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED", crash_phase is not None)
    denied = outcome == "chat-denied"
    final_answer = "The request was denied." if denied else "The approved delivery is complete."
    principal = authenticated_principal_fixture(
        user_id=admission_fixture.OWNER,
        tenant_name=processing_tenant,
        email="approved-owner@example.test",
        name="Approved owner",
    )
    monkeypatch.setattr(settings.settings, "AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED", True)
    monkeypatch.setattr(settings.settings, "AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED", False)
    sink = tmp_path / "delivered.jsonl"

    async def deliver(body: str, *, runtime: ToolRuntimeContext):
        assert runtime.execution.user_approved is True
        assert runtime.identity.user_id == principal.user_id
        assert runtime.identity.user_email == "approved-owner@example.test"
        with sink.open("a") as output:
            output.write(json.dumps({"body": body, "call_id": runtime.execution.call_id}) + "\n")
        return {"delivered": body}

    from agentflow_core.approval_config import ApprovalConfig

    model_requests = []
    if is_chat:
        from copy import deepcopy
        from types import SimpleNamespace

        from agentflow_core.utils.service_registry import ServiceRegistry
        from tests.utils.mock_services import MockLLMService

        class ChatModel(MockLLMService):
            def _get_intelligent_response(self, messages, tools):
                if not tools:
                    return "Approval test", None
                model_requests.append(deepcopy(messages))
                if len(model_requests) == 1:
                    return None, [
                        SimpleNamespace(
                            id="call_approved_chat_tool",
                            function=SimpleNamespace(name=tool.name, arguments=json.dumps({"body": "accepted"})),
                        )
                    ]
                return final_answer, None

        model = ChatModel()
        monkeypatch.setitem(ServiceRegistry._services, "llm_service", model)
        monkeypatch.setattr("agentflow_core.agents.agent.get_llm_service", lambda: model)

    tool = Tool(
        name=f"foreground_send_{uuid4().hex[:8]}",
        description="Send once after approval",
        func=deliver,
        auth="service",
        supports_async=True,
        side_effects="once",
        approval_config=ApprovalConfig(timeout_seconds=None),
    )
    tool_registry.register_tool(tool)
    database = await get_database()
    async with get_async_session() as session, session.begin():
        session.add(
            ToolModel(
                is_public=True,
                id=UUID(str(tool.id)),
                name=tool.name,
                description=tool.description,
                source="system",
                available=True,
                configuration={"auth": "service", "supports_async": True},
            )
        )
    await AgentCatalogStore(database).assign_tool_to_agent(agent_id, str(tool.id))
    await shared.get_agent_registry().invalidate_cache(agent_id)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(execution.router, prefix="/api/v1")
    app.include_router(approval.router, prefix="/api/v1")
    app.include_router(runs.router, prefix="/api/v1")
    app.include_router(conversations.router, prefix="/api/v1")
    app.dependency_overrides[execution.get_current_principal] = lambda: principal
    app.dependency_overrides[approval.get_current_user] = lambda: principal
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal
    app.dependency_overrides[resolve_conversation_principal] = lambda: principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://approval.test") as client:
        response = await asyncio.wait_for(
            client.post(
                f"/api/v1/agents/{agent_id}/chat" if is_chat else f"/api/v1/agents/{agent_id}/tools/{tool.name}/run",
                headers={"Authorization": "Bearer foreground-private-token"},
                json={
                    "conversation_id": conversation_id,
                    "message": "Please send the accepted delivery.",
                    "message_id": "message_approved_chat",
                    "stream": True,
                    "max_turns": 2,
                    "selected_tools": [tool.name],
                }
                if is_chat
                else {"conversation_id": conversation_id, "arguments": {"body": "accepted"}, "stream": True},
            ),
            timeout=10,
        )
        assert response.status_code == 200, response.text
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        cards = [event for event in events if event["type"] == "approval_required"]
        assert cards, events
        [card] = cards
        [request] = await ArtifactService.list_approval_requests(conversation_id)
        assert request.id == card["content"]["id"]
        assert request.dispatch_wait_job_id is not None
        assert request.call_id == (card["content"]["call_id"] if is_chat else card["call_id"])
        [run] = await ConversationService.list_runs(conversation_id)
        assert run.status == "waiting_for_user"
        if is_chat:
            assert run.root_call_id != request.call_id and len(model_requests) == 1
        else:
            assert run.root_call_id == request.call_id
        assert not sink.exists()
        assert get_approval_manager().pending_requests == {} and get_approval_manager().response_futures == {}
        # SSE completion precedes the detached producer's root-turn cleanup.
        await asyncio.wait_for(lease_released.wait(), timeout=5)
        async with get_async_session() as session:
            retained_checkpoint = await session.scalar(
                sa.text("SELECT checkpoint FROM foreground_approval_checkpoints WHERE job_id=:id"),
                {"id": request.dispatch_wait_job_id},
            )
            assert "foreground-private-token" not in json.dumps(retained_checkpoint)
            if is_chat:
                cursor = retained_checkpoint["agent_continuation"]
                assert cursor["turn_budget"]["turn"] == 1
                assert cursor["turn_budget"]["base_max_turns"] == 2
                assert cursor["parameters"]["model"] == "openai/gpt-5.4"
            assert (
                await session.scalar(
                    sa.text("SELECT owner_id FROM conversation_root_turn_leases WHERE conversation_id=:id"),
                    {"id": conversation_id},
                )
                is None
            )
        preserve_journal = crash_phase == "tool_complete" or stop_after_crash
        connected = None
        if not preserve_journal:
            await restartable_redis()
        get_approval_manager.cache_clear()
        await shared.get_agent_registry().invalidate_cache(agent_id)
        if preserve_journal:
            from agentflow_core.execution.detached_run_state import subscriber_count

            if stop_after_crash:
                from agentflow_core.utils.redis_pool import get_blocking_redis

                # The run event stream reads on the blocking-command client; shorten its XREAD wait
                # so the reader sees the stop well inside this test's 5 s stream deadline.
                redis = await get_blocking_redis()
                read = redis.xread

                async def short_poll(*args, **kwargs):
                    return await read(*args, **{**kwargs, "block": 100})

                monkeypatch.setattr(redis, "xread", short_poll)
            connected = asyncio.create_task(client.get(f"/api/v1/runs/{run.id}/events"))
            replay_reads.append(connected)
            async with asyncio.timeout(5):
                while await subscriber_count(run.root_call_id) != 1:
                    await asyncio.sleep(0.01)
        else:
            assert (await client.get(f"/api/v1/runs/{run.id}/events")).status_code == 410
        reloaded = Tool(
            name=tool.name,
            description=tool.description,
            func=deliver,
            auth="service",
            supports_async=True,
            side_effects="once",
            approval_config=None,
        )
        assert reloaded.id != tool.id
        tool_registry.register_tool(reloaded)
        if outcome == "cancel-race":
            observe = dispatch_wait_queries.dispatch_wait_is_active

            async def cancel_after_active_read(current, **kwargs):
                active = await observe(current, **kwargs)
                assert active is True
                async with get_async_session() as session, session.begin():
                    await session.execute(
                        sa.text("UPDATE conversation_runs SET status='cancelled' WHERE id=:id"), {"id": run.id}
                    )
                return active

            monkeypatch.setattr(dispatch_wait_queries, "dispatch_wait_is_active", cancel_after_active_read)
        decision = await client.post(
            f"/api/v1/approvals/{request.id}/respond", json={"status": "denied" if denied else "approved"}
        )
        if outcome == "cancel-race":
            assert decision.status_code == 503, decision.text
            assert decision.json()["detail"]["code"] == "approval_resolution_pending"
            assert await ArtifactService.get_approval_response(request.id) is None
            assert not sink.exists()
            assert (await ConversationService.get_run(run.id)).status == "cancelled"
            register_app_job_runtimes()
            worker = BatchJobWorker(tenant=processing_tenant)
            try:
                await worker.poll()
            finally:
                await worker.shutdown_background_tasks()
            assert (await get_status(request.dispatch_wait_job_id))["status"] == "cancelled"
            assert not sink.exists()
            return
        assert decision.status_code == 200, decision.text
        if outcome == "failed-job":
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE batch_jobs SET status='failed' WHERE id=:id"),
                    {"id": request.dispatch_wait_job_id},
                )
        if outcome == "chat-interrupted":
            # Restore the persisted start marker left by a killed predecessor.
            # No new issuer may infer that an external effect did not happen.
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE foreground_approval_checkpoints SET started_at=clock_timestamp() WHERE job_id=:id"),
                    {"id": request.dispatch_wait_job_id},
                )
        if crash_phase is not None:
            # A separate worker dies with os._exit after its actual PG commit.
            # No generator/finalizer may manufacture a graceful terminal result.
            process = await create_fast_child(
                "-m",
                "tests.fixtures.foreground_step_process",
                request.dispatch_wait_job_id,
                processing_tenant,
                principal.user_id,
                tool.name,
                str(sink),
                crash_phase,
                warm=True,
                reports_ready=True,
                varies=("TENANT", "OPENROUTER_API_BASE"),
                cold=outcome == "chat-crash-prepared",
                cwd=Path(__file__).parents[2],
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env={**os.environ, "TENANT": processing_tenant},
            )
            try:
                output, _ = await asyncio.wait_for(process.communicate(), 30)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            assert process.returncode == 73, output.decode()
            async with get_async_session() as session, session.begin():
                saved_phase = await session.scalar(
                    sa.text("SELECT step_recovery->>'phase' FROM foreground_approval_checkpoints WHERE job_id=:id"),
                    {"id": request.dispatch_wait_job_id},
                )
                assert saved_phase == crash_phase
                assert (await ConversationService.get_run(run.id)).status == "running"
                await session.execute(
                    sa.text(
                        "UPDATE batch_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:id"
                    ),
                    {"id": request.dispatch_wait_job_id},
                )
                await session.execute(
                    sa.text(
                        "UPDATE conversation_root_turn_leases SET expires_at=clock_timestamp()-interval '1 second' "
                        "WHERE conversation_id=:id"
                    ),
                    {"id": conversation_id},
                )
            if crash_phase in {"prepared", "tool_complete"}:
                # General HTTP/sweeper recovery must leave the positively owned
                # step to its durable worker, even when both owners are dead.
                async with get_async_session() as session, session.begin():
                    await session.execute(
                        sa.text(
                            "UPDATE conversation_runs SET updated_at=(now() AT TIME ZONE 'UTC')-interval '1 hour' "
                            "WHERE id=:id"
                        ),
                        {"id": run.id},
                    )
                stale = await ConversationService.get_run(run.id)
                assert await ConversationService.reap_orphaned_run(stale) is None
                assert conversation_id not in await ConversationService.sweep_orphaned_runs()
            from agentflow_core.batch.async_job_recovery import recover_stale_async_jobs
            from agentflow_core.execution.root_turn import _LegacyTurnKey
            from agentflow_core.utils.redis_pool import get_shared_redis

            redis = await get_shared_redis()
            # Advance only this dead producer's compatibility TTL; retain its journal.
            await redis.pexpire(_LegacyTurnKey(processing_tenant, conversation_id).key, 1)
            await asyncio.sleep(0.02)
            assert await recover_stale_async_jobs(processing_tenant) == 1
            assert not sink.exists() if crash_phase == "prepared" else len(sink.read_text().splitlines()) == 1
            if terminal_successor:
                from agentflow_core.batch.job_store import fail_queued_job_if_generation

                assert (
                    await fail_queued_job_if_generation(
                        job_id=request.dispatch_wait_job_id, claim_generation=1, error="Recovery attempts exhausted"
                    )
                    is True
                )
                assert await ConversationService.sweep_orphaned_runs() == [conversation_id]
                closed = await ConversationService.get_run(run.id)
                assert closed.status == "failed" and closed.error_info["error_type"] == "OrphanedConversationRun"
                assert not sink.exists() and len(model_requests) == 1
                return
            if stop_after_crash:
                from agentflow_core.app.endpoints.cancellation import authenticate_cancellation_principal

                app.dependency_overrides[authenticate_cancellation_principal] = lambda: principal
                stopped = await client.post(f"/api/v1/runs/{run.id}/cancel")
                assert stopped.status_code == 200, stopped.text
                assert stopped.json()["status"] == "cancellation_requested"

        register_app_job_runtimes()
        worker = BatchJobWorker(tenant=processing_tenant)
        try:
            await worker.poll()
            tasks = tuple(worker._async_job_tasks.values())
            if outcome == "failed-job":
                assert not tasks and not sink.exists()
                interrupted = await ConversationService.get_run(run.id)
                assert interrupted.status == "failed"
                assert interrupted.error_info["error_type"] == "ForegroundApprovalOutcomeUnknown"
                return
            if stop_after_crash:
                await asyncio.wait_for(asyncio.gather(*tasks), 15)
                assert (await ConversationService.get_run(run.id)).status == "cancelled"
                assert (await get_status(request.dispatch_wait_job_id))["status"] == "cancelled"
                assert not sink.exists() and len(model_requests) == 1
                assert connected is not None
                ended = await asyncio.wait_for(connected, 5)
                assert ended.status_code == 200
                frames = [json.loads(line[6:]) for line in ended.text.splitlines() if line.startswith("data: ")]
                assert frames[-1]["type"] == "stream_detached"
                assert frames[-1]["content"]["reason"] == "replay_unavailable"
                snapshot = await client.get(f"/api/v1/runs/{run.id}")
                assert snapshot.status_code == 200 and snapshot.json()["status"] == "cancelled"
                return
            assert tasks, "The real worker must discover the accepted foreground continuation"
            await asyncio.wait_for(asyncio.gather(*tasks), 15)
        finally:
            await worker.shutdown_background_tasks()
        assert worker._background_capacity.active_count == 0
        if outcome == "chat-interrupted" or crash_phase in {"tool_dispatching", "model_dispatching"}:
            interrupted = await ConversationService.get_run(run.id)
            assert interrupted.status == "failed"
            assert interrupted.error_info["error_type"] == "ForegroundApprovalOutcomeUnknown"
            assert (await get_status(request.dispatch_wait_job_id))["status"] == "failed"
            assert len(model_requests) == 1
            assert not sink.exists() if crash_phase is None else len(sink.read_text().splitlines()) == 1
            return
        completed = await ConversationService.get_run(run.id)
        assert completed is not None and completed.status == "completed", completed
        assert (await get_status(request.dispatch_wait_job_id))["status"] == "completed"
        if connected is not None:
            live = await asyncio.wait_for(connected, 5)
            assert live.status_code == 200 and final_answer in live.text
            ids = [line[4:] for line in live.text.splitlines() if line.startswith("id: ")]
            assert len(ids) == len(set(ids)) and len(ids) > 2
            replay = await client.get(f"/api/v1/runs/{run.id}/events", headers={"Last-Event-ID": ids[0]})
            assert replay.status_code == 200 and final_answer in replay.text
            assert [line[4:] for line in replay.text.splitlines() if line.startswith("id: ")] == ids[1:]
        if crash_phase is not None:
            async with get_async_session() as session:
                retained = await session.scalar(
                    sa.text("SELECT step_recovery FROM foreground_approval_checkpoints WHERE job_id=:id"),
                    {"id": request.dispatch_wait_job_id},
                )
            assert len(retained["generations"]) == 3 and retained["claim_generation"] == 2
        if denied:
            assert not sink.exists()
        else:
            assert [json.loads(line) for line in sink.read_text().splitlines()] == [
                {"body": "accepted", "call_id": request.call_id}
            ]
        part_id = build_execution_part_id(conversation_id, request.call_id)
        part = await ConversationService.get_conversation_part(part_id, conversation_id=conversation_id)
        result = await ConversationService.get_conversation_part(
            build_execution_response_part_id(part_id), conversation_id=conversation_id
        )
        assert part.status == "completed"
        if denied:
            assert result.output_data["terminal_outcome"] == "approval_denied"
        else:
            assert result.output_data == {"delivered": "accepted"}
        [retained] = await ArtifactService.list_approval_requests(conversation_id)
        assert retained.id == request.id and retained.status.value == ("denied" if denied else "approved")
        async with get_async_session() as session, session.begin():
            await session.execute(
                sa.text("UPDATE batch_jobs SET status='queued', completed_at=NULL WHERE id=:id"),
                {"id": request.dispatch_wait_job_id},
            )
        replay_worker = BatchJobWorker(tenant=processing_tenant)
        try:
            await replay_worker.poll()
            await asyncio.wait_for(asyncio.gather(*replay_worker._async_job_tasks.values()), 15)
        finally:
            await replay_worker.shutdown_background_tasks()
        assert not sink.exists() if denied else len(sink.read_text().splitlines()) == 1
        assert len(await ConversationService.list_runs(conversation_id)) == 1
        if is_chat:
            assert len(model_requests) == 2, "The accepted first model turn must never be replayed"
            assert [call["model"] for call in model.calls_made if call["tools"]] == ["openai/gpt-5.4", "openai/gpt-5.4"]
            assert len([row for row in model_requests[-1] if row["role"] == "user"]) == 1
            [tool_result] = [row for row in model_requests[-1] if row["role"] == "tool"]
            assert tool_result["tool_call_id"] == request.call_id
            assert ("approval_denied" if denied else "accepted") in tool_result["content"]
            parts = await ConversationService.get_conversation_parts(conversation_id)
            assert any(part.content == final_answer for part in parts)
            from agentflow_core.utils.async_tasks import drain_background_tasks

            await drain_background_tasks()
            async with get_async_session() as session:
                audit = await session.scalar(
                    sa.text(
                        "SELECT custom_metrics FROM execution_metrics WHERE call_id=:id AND execution_type='agent'"
                    ),
                    {"id": run.root_call_id},
                )
            assert audit["turn_budget"]["remaining_turns"] == 0
            assert audit["turn_budget"]["base_max_turns"] == 2
