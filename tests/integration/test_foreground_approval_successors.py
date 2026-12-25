"""Linked foreground waits preserve prior decisions instead of replacing their evidence."""

import importlib
import json
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_database
from tests.fixtures.fast_child import create_fast_child
from tests.fixtures.provider_http import block_external_provider_http  # noqa: F401
from tests.integration.test_chat_turn_admission import chat  # noqa: F401
from tests.integration.test_durable_approval_dispatch import restartable_redis  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_populated_successor_upgrade_keeps_waiting_and_completed_checkpoint_evidence(
    processing_tenant, monkeypatch
):
    migration = importlib.import_module("agentflow_core.migrations.versions.0426_foreground_approval_successors")
    db = await get_database()
    async with db.engine.begin() as connection:
        await connection.execute(
            sa.text("""CREATE TEMP TABLE foreground_approval_checkpoints (
            job_id varchar PRIMARY KEY, run_id varchar NOT NULL UNIQUE,
            checkpoint jsonb NOT NULL, original_writer jsonb NOT NULL,
            parked_at timestamptz, started_at timestamptz, step_recovery jsonb,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()) ON COMMIT DROP""")
        )
        await connection.execute(
            sa.text("""INSERT INTO foreground_approval_checkpoints
            (job_id,run_id,checkpoint,original_writer,parked_at,started_at)
            VALUES ('waiting','run-waiting','{"kind":"agent_tool","request_part_id":"original-wait"}',
                CAST(:waiting_writer AS jsonb),clock_timestamp(),NULL),
                ('completed','run-completed','{"kind":"direct_tool","request_part_id":"original-complete"}',
                CAST(:completed_writer AS jsonb),clock_timestamp(),clock_timestamp())"""),
            {
                "waiting_writer": json.dumps({"issuer": {"generation": 7}}),
                "completed_writer": json.dumps({"issuer": {"generation": 3}}),
            },
        )
        before = (
            (
                await connection.execute(
                    sa.text("SELECT to_jsonb(saved) FROM foreground_approval_checkpoints saved ORDER BY job_id")
                )
            )
            .scalars()
            .all()
        )

        def upgrade(sync):
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(sync)))
            migration.upgrade()

        await connection.run_sync(upgrade)
        after = (
            (
                await connection.execute(
                    sa.text(
                        "SELECT to_jsonb(saved)-'predecessor_job_id' "
                        "FROM foreground_approval_checkpoints saved ORDER BY job_id"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert after == before
        assert (
            await connection.execute(
                sa.text("SELECT predecessor_job_id FROM foreground_approval_checkpoints ORDER BY job_id")
            )
        ).scalars().all() == [None, None]
        await connection.execute(
            sa.text("""INSERT INTO foreground_approval_checkpoints
            (job_id,run_id,checkpoint,original_writer,predecessor_job_id)
            VALUES ('successor','run-waiting','{}','{}','waiting')""")
        )
        with pytest.raises(sa.exc.IntegrityError, match="uq_foreground_approval_initial_run"):
            async with connection.begin_nested():
                await connection.execute(
                    sa.text("""INSERT INTO foreground_approval_checkpoints
                    (job_id,run_id,checkpoint,original_writer)
                    VALUES ('second-initial','run-waiting','{}','{}')""")
                )
        with pytest.raises(sa.exc.IntegrityError, match="uq_foreground_approval_successor"):
            async with connection.begin_nested():
                await connection.execute(
                    sa.text("""INSERT INTO foreground_approval_checkpoints
                    (job_id,run_id,checkpoint,original_writer,predecessor_job_id)
                    VALUES ('competing-successor','run-waiting','{}','{}','waiting')""")
                )
        # Rolling the schema back must never discard accepted successor history.
        with pytest.raises(sa.exc.DBAPIError, match="Retain foreground successor history"):
            async with connection.begin_nested():
                await connection.run_sync(lambda _sync: migration.downgrade())


async def test_second_root_wait_survives_worker_and_redis_loss_without_repeating_effects_or_charges(
    chat,  # noqa: F811
    restartable_redis,  # noqa: F811
    processing_tenant,
    monkeypatch,
    tmp_path,
    block_external_provider_http,  # noqa: F811
):
    import asyncio
    from datetime import datetime, timezone
    from decimal import Decimal
    import os
    from uuid import UUID, uuid4

    from aiohttp import web
    from fastapi import FastAPI
    import httpx

    from agentflow_core.app.endpoints import approval, conversations, execution, runs, shared
    from agentflow_core.app.job_runtimes import register_app_job_runtimes
    from agentflow_core.approval_config import ApprovalConfig
    from agentflow_core.artifacts.artifact_service import ArtifactService
    from agentflow_core.batch.async_job_recovery import recover_stale_async_jobs
    from agentflow_core.batch.job_store import (
        BatchJobDeletionConflict,
        delete_job,
        get_status,
    )
    from agentflow_core.budget.funder_reconciliation import reconcile_due_funders, reconcile_funder
    from agentflow_core.budget.funder_runtime import (
        close_funder_runtime,
        load_runtime_fence,
        runtime_authority,
        start_funder_runtime,
    )
    from agentflow_core.budget.user_reconciliation import reconcile_users
    from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
    from agentflow_core.config import settings
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.database.connection import get_async_session
    from agentflow_core.database.migration_models import ToolModel
    from agentflow_core.llm import litellm_service
    from agentflow_core.outbox_service import drain_outbox
    from agentflow_core.tools.approval_manager import get_approval_manager
    from agentflow_core.tools.foreground_approvals import reconcile_foreground_approval_lifecycle
    from agentflow_core.tools.registry import tool_registry
    from agentflow_core.tools.runtime_context import ToolRuntimeContext
    from agentflow_core.tools.tool import Tool
    from agentflow_core.utils.service_registry import ServiceRegistry
    from agentflow_core.workers.batch_worker import BatchJobWorker
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
    from tests.integration.test_chat_turn_admission import OWNER

    _client, agent_id, conversation_id = chat
    principal = authenticated_principal_fixture(
        user_id=OWNER,
        tenant_name=processing_tenant,
        email="chain-owner@example.test",
        name="Chain owner",
    )
    for setting in (
        "AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED",
        "AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED",
        "AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED",
    ):
        monkeypatch.setattr(settings.settings, setting, True)
    monkeypatch.setenv("OPENROUTER_API_KEY", "local-chain-wire-key")
    monkeypatch.setattr("agentflow_core.llm.counter_redis.REDIS_URL", settings.settings.REDIS_URL)
    sink = tmp_path / "chain-deliveries.jsonl"
    requests = []
    model = "openrouter/anthropic/claude-sonnet-4.6"

    async def deliver(body: str, *, runtime: ToolRuntimeContext):
        assert runtime.execution.user_approved is True
        assert runtime.identity.user_id == OWNER
        assert runtime.identity.user_email == "chain-owner@example.test"
        with sink.open("a") as output:
            output.write(json.dumps({"body": body, "call_id": runtime.execution.call_id}) + "\n")
        return {"delivered": body}

    tool = Tool(
        name="chain_send_" + uuid4().hex[:8],
        description="Send once after approval",
        func=deliver,
        auth="service",
        supports_async=True,
        side_effects="once",
        approval_config=ApprovalConfig(timeout_seconds=None),
    )
    tool_registry.register_tool(tool)
    db = await get_database()
    async with get_async_session() as session, session.begin():
        session.add(
            ToolModel(
                is_public=True,
                id=UUID(str(tool.id)),
                name=tool.name,
                description=tool.description,
                source="system",
                available=True,
                configuration={"require_approval": True, "approval_timeout": None},
            )
        )
    assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, str(tool.id))
    await AgentCatalogStore(db).update_agent(agent_id, {"llm_config": {"model": model}, "max_turns": 3})
    await shared.get_agent_registry().invalidate_cache(agent_id)

    async def provider(request):
        payload = await request.json()
        requests.append(payload)
        (tmp_path / "provider-requests.json").write_text(json.dumps(requests))
        n = len(requests)
        assert n <= 3, "A completed provider turn was replayed"
        if n < 3:
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"chain-call-{n}",
                        "type": "function",
                        "function": {"name": tool.name, "arguments": json.dumps({"body": f"accepted-{n}"})},
                    }
                ]
            }
            if n == 2:
                delta["reasoning"] = "The second delivery needs its own decision."
            finish = "tool_calls"
        else:
            delta, finish = {"content": "Both approved deliveries are complete."}, "stop"
        frames = [
            {"id": f"gen-chain-{n}", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"id": f"gen-chain-{n}", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {
                "id": f"gen-chain-{n}",
                "choices": [],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.0001},
            },
        ]
        return web.Response(
            text="".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n",
            content_type="text/event-stream",
        )

    provider_app = web.Application()
    provider_app.router.add_post("/v1/chat/completions", provider)
    runner = web.AppRunner(provider_app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monkeypatch.setenv("OPENROUTER_API_BASE", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setitem(ServiceRegistry._services, "llm_service", litellm_service.LiteLLMService())
    await close_funder_runtime()
    await start_funder_runtime()
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    for router in (execution.router, approval.router, conversations.router, runs.router):
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[execution.get_current_principal] = lambda: principal
    app.dependency_overrides[approval.get_current_user] = lambda: principal
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal
    app.dependency_overrides[resolve_conversation_principal] = lambda: principal
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://chain.test") as client:
            response = await client.post(
                f"/api/v1/agents/{agent_id}/chat",
                headers={"Authorization": "Bearer chain-private-token"},
                json={
                    "conversation_id": conversation_id,
                    "message": "Send both approved deliveries.",
                    "message_id": "message_chain_" + uuid4().hex,
                    "stream": True,
                    "max_turns": 3,
                    "selected_tools": [tool.name],
                },
            )
            assert response.status_code == 200, response.text
            cards = await ArtifactService.list_approval_requests(conversation_id)
            assert len(cards) == 1, response.text
            [first] = cards
            [run] = await ConversationService.list_runs(conversation_id)
            assert run.status == "waiting_for_user" and len(requests) == 1 and not sink.exists()
            await drain_outbox(limit=100)
            approved = await client.post(f"/api/v1/approvals/{first.id}/respond", json={"status": "approved"})
            assert approved.status_code == 200, approved.text
            process = await create_fast_child(
                "-m",
                "tests.fixtures.foreground_successor_process",
                first.dispatch_wait_job_id,
                processing_tenant,
                OWNER,
                tool.name,
                str(sink),
                warm=False,
                cold=True,
                reports_ready=True,
                cwd=Path(__file__).parents[2],
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env={**os.environ, "TENANT": processing_tenant},
            )
            try:
                output, _ = await asyncio.wait_for(process.communicate(), 60)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            (tmp_path / "worker.log").write_bytes(output)
            assert process.returncode == 73, {
                "worker": output.decode()[-3500:],
                "tool_replies": [row for row in requests[-1]["messages"] if row["role"] == "tool"],
            }
            cards = await ArtifactService.list_approval_requests(conversation_id)
            [second] = [card for card in cards if card.id != first.id]
            assert second.call_id != first.call_id and second.user_id == OWNER
            assert len(requests) == 2 and len(sink.read_text().splitlines()) == 1
            assert (await ConversationService.get_run(run.id)).status == "waiting_for_user"
            async with get_async_session() as session, session.begin():
                saved = (
                    (
                        await session.execute(
                            sa.text(
                                "SELECT job_id,predecessor_job_id,checkpoint "
                                "FROM foreground_approval_checkpoints WHERE run_id=:id"
                            ),
                            {"id": run.id},
                        )
                    )
                    .mappings()
                    .all()
                )
                assert {row["job_id"]: row["predecessor_job_id"] for row in saved} == {
                    first.dispatch_wait_job_id: None,
                    second.dispatch_wait_job_id: first.dispatch_wait_job_id,
                }
                assert "chain-private-token" not in json.dumps([dict(row) for row in saved])
                assert (
                    await session.scalar(
                        sa.text("SELECT count(*) FROM persistence_outbox WHERE payload->'writer'->>'run_id'=:id"),
                        {"id": run.id},
                    )
                    > 0
                )
                await session.execute(
                    sa.text(
                        "UPDATE batch_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:id"
                    ),
                    {"id": first.dispatch_wait_job_id},
                )
                await session.execute(
                    sa.text(
                        "UPDATE conversation_root_turn_leases "
                        "SET expires_at=clock_timestamp()-interval '1 second' WHERE conversation_id=:id"
                    ),
                    {"id": conversation_id},
                )
            await close_funder_runtime()
            await restartable_redis()
            await start_funder_runtime()
            get_approval_manager.cache_clear()
            reconnected = await client.get("/api/v1/approvals/pending", params={"tool_name": tool.name})
            assert reconnected.status_code == 200, reconnected.text
            assert {row["id"] for row in reconnected.json()["approvals"]} == {second.id}
            assert reconnected.json()["pending"] == 1
            await shared.get_agent_registry().invalidate_cache(agent_id)
            await drain_outbox(limit=100)
            async with get_async_session() as session:
                assert (
                    await session.scalar(
                        sa.text("SELECT count(*) FROM persistence_outbox WHERE payload->'writer'->>'run_id'=:id"),
                        {"id": run.id},
                    )
                    == 0
                )
            assert await recover_stale_async_jobs(processing_tenant) == 1
            register_app_job_runtimes()
            worker = BatchJobWorker(tenant=processing_tenant)
            try:
                await worker.poll()
                await asyncio.wait_for(asyncio.gather(*worker._async_job_tasks.values()), 20)
                assert (await get_status(first.dispatch_wait_job_id))["status"] == "completed"
                assert await reconcile_foreground_approval_lifecycle() == 0
                assert (await ConversationService.get_run(run.id)).status == "waiting_for_user"
                assert len(requests) == 2 and len(sink.read_text().splitlines()) == 1
                with pytest.raises(BatchJobDeletionConflict, match="retains this predecessor"):
                    await delete_job(first.dispatch_wait_job_id)
                other = authenticated_principal_fixture(
                    user_id=canonical_test_user_id("chain-other"), tenant_name=processing_tenant
                )
                app.dependency_overrides[approval.get_current_user] = lambda: other
                refused = await client.post(f"/api/v1/approvals/{second.id}/respond", json={"status": "approved"})
                assert refused.status_code == 403, refused.text
                assert await ArtifactService.get_approval_response(second.id) is None
                app.dependency_overrides[approval.get_current_user] = lambda: principal
                decision = await client.post(f"/api/v1/approvals/{second.id}/respond", json={"status": "approved"})
                assert decision.status_code == 200, decision.text
                saved_decision = await ArtifactService.get_approval_response(second.id)
                assert saved_decision.approver == OWNER
                repeated = await client.post(f"/api/v1/approvals/{second.id}/respond", json={"status": "approved"})
                assert repeated.status_code == 409, repeated.text
                assert repeated.json()["detail"]["code"] == "approval_resolved"
                assert repeated.json()["detail"]["approval_status"] == "approved"
                assert await ArtifactService.get_approval_response(second.id) == saved_decision
                # Disabling new admissions never abandons an already accepted wait.
                monkeypatch.setattr(settings.settings, "AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED", False)
                await worker.poll()
                await asyncio.wait_for(asyncio.gather(*worker._async_job_tasks.values()), 20)
                deferred = await get_status(second.dispatch_wait_job_id)
                assert deferred["status"] == "queued"
                assert (await ConversationService.get_run(run.id)).status == "waiting_for_user"
                assert len(requests) == 2 and len(sink.read_text().splitlines()) == 1
                async with get_async_session() as session:
                    assert (
                        await session.execute(
                            sa.text(
                                "SELECT checkpoint.started_at,job.failed_attempts FROM foreground_approval_checkpoints "
                                "checkpoint JOIN batch_jobs job ON job.id=checkpoint.job_id WHERE job.id=:id"
                            ),
                            {"id": second.dispatch_wait_job_id},
                        )
                    ).one() == (None, 0)
                # Normal privileged recovery rebuilds from immutable SQL charges, never an empty reset.
                fence = await load_runtime_fence(
                    get_async_session, context=principal.runtime_budget_context, instant=datetime.now(timezone.utc)
                )
                authority = runtime_authority()
                recovery = await reconcile_funder(get_async_session, authority, fence)
                assert recovery in {"recovered", "checkpointed"}, recovery
                for _ in range(5):
                    if recovery == "recovered":
                        break
                    page = await reconcile_due_funders(get_async_session, authority)
                    if page == {"recovered": 1}:
                        recovery = "recovered"
                    else:
                        assert page == {"checkpointed": 1}, page
                assert recovery == "recovered", "The bounded SQL recovery must finish this two-attempt ledger"
                fence = await load_runtime_fence(
                    get_async_session, context=principal.runtime_budget_context, instant=datetime.now(timezone.utc)
                )
                assert await reconcile_users(
                    get_async_session,
                    authority,
                    tenant_id=processing_tenant,
                    shard=fence.shard,
                    period_start=fence.period_start,
                )
                user_counter = UserCounter(fence.shard, fence.period_start, OWNER)
                assert (await UserRedisCounter(authority.redis).read(user_counter))[1:] == (Decimal("0.0002"), 0)
                live = await authority.read(fence)
                assert (live.settled_usd, live.reserved_usd, live.active_attempts) == (Decimal("0.0002"), 0, 0)
                async with get_async_session() as session, session.begin():
                    await session.execute(
                        sa.text("UPDATE batch_jobs SET run_after=clock_timestamp() WHERE id=:id AND status='queued'"),
                        {"id": second.dispatch_wait_job_id},
                    )
                await worker.poll()
                await asyncio.wait_for(asyncio.gather(*worker._async_job_tasks.values()), 20)
                await worker.poll()
            finally:
                await worker.shutdown_background_tasks()
            assert (await ConversationService.get_run(run.id)).status == "completed"
            assert (await get_status(second.dispatch_wait_job_id))["status"] == "completed"
            visible = await client.get(f"/api/v1/conversations/{conversation_id}/timeline")
            assert visible.status_code == 200, visible.text
            assert [
                row["content"]
                for row in visible.json()["messages"]
                if row["role"] == "assistant" and row["content"] == "Both approved deliveries are complete."
            ] == ["Both approved deliveries are complete."]
            deliveries = [json.loads(line) for line in sink.read_text().splitlines()]
            assert [delivery["body"] for delivery in deliveries] == ["accepted-1", "accepted-2"]
            assert len({delivery["call_id"] for delivery in deliveries}) == 2 and len(requests) == 3
            continued_history = requests[-1]["messages"]
            assert len([message for message in continued_history if message["role"] == "user"]) == 1
            assert [message["tool_call_id"] for message in continued_history if message["role"] == "tool"] == [
                "chain-call-1",
                "chain-call-2",
            ]
            await drain_outbox(limit=100)
            async with get_async_session() as session:
                usages = (
                    await session.execute(
                        sa.text("""SELECT usage_event_key,total_cost_usd
                    FROM llm_usage_events WHERE conversation_id=:id AND model_name=:model"""),
                        {"id": conversation_id, "model": model},
                    )
                ).all()
                assert len(usages) == 3 and len({row.usage_event_key for row in usages}) == 3
                assert sum(row.total_cost_usd for row in usages) == Decimal("0.0003")
            live = await authority.read(fence)
            assert (live.settled_usd, live.reserved_usd, live.active_attempts) == (Decimal("0.0003"), 0, 0)
            assert (await UserRedisCounter(authority.redis).read(user_counter))[1:] == (Decimal("0.0003"), 0)
    finally:
        await close_funder_runtime()
        await runner.cleanup()
