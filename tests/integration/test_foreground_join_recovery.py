"""Funded native HTTP root recovery at a complete join, without replaying its tool."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from aiohttp import web
import pytest
import sqlalchemy as sa

from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from tests.fixtures.fast_child import create_fast_child
from tests.fixtures.provider_http import block_external_provider_http  # noqa: F401
from tests.integration.test_chat_turn_admission import OWNER, chat  # noqa: F401
from tests.integration.test_durable_approval_dispatch import restartable_redis  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("block_external_provider_http"),
    pytest.mark.prepared_catalog("OPENAI_API_KEY"),
]


@pytest.mark.protected_behavior("foreground-safe-join-recovery")
@pytest.mark.parametrize(
    "scenario",
    [
        "joined",
        "live",
        "shutdown",
        "model_dispatching",
        "definition",
        "availability",
        "stop",
        "parallel",
        "user-catalog",
        "service-sync",
        "approval-after-recovery",
    ],
)
async def test_ordinary_root_recovers_only_its_certified_join(
    chat,  # noqa: F811
    restartable_redis,  # noqa: F811
    processing_tenant,
    monkeypatch,
    tmp_path,
    scenario,  # noqa: F811
):
    from agentflow_core.app.job_runtimes import register_app_job_runtimes
    from agentflow_core.approval_config import ApprovalConfig
    from agentflow_core.budget.funder_reconciliation import reconcile_due_funders, reconcile_funder
    from agentflow_core.budget.funder_runtime import (
        close_funder_runtime,
        load_runtime_fence,
        runtime_authority,
        start_funder_runtime,
    )
    from agentflow_core.budget.user_reconciliation import reconcile_users
    from agentflow_core.config import settings
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.database.connection import get_async_session, get_database
    from agentflow_core.database.migration_models import ToolModel
    from agentflow_core.llm.litellm_service import LiteLLMService
    from agentflow_core.tools.registry import tool_registry
    from agentflow_core.tools.runtime_context import ToolRuntimeContext
    from agentflow_core.tools.tool import Tool
    from agentflow_core.utils.service_registry import ServiceRegistry
    from agentflow_core.workers.batch_worker import BatchJobWorker
    from tests.fixtures.internal_proxy import configure_test_internal_proxy
    from tests.fixtures.principals import authenticated_principal_fixture

    _client, agent_id, conversation_id = chat
    db = await get_database()
    configure_test_internal_proxy(monkeypatch)
    monkeypatch.setattr(settings.settings, "AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED", True)
    monkeypatch.setenv("OPENROUTER_API_KEY", "local-ordinary-key")
    model = "openrouter/anthropic/claude-sonnet-4.6"
    principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=processing_tenant)
    sink = tmp_path / "deliveries.jsonl"

    async def forbidden(body: str, *, runtime: ToolRuntimeContext):
        raise AssertionError("The recovery worker replayed a completed side effect")

    tool = Tool(
        name="ordinary_send_" + uuid4().hex[:8],
        description="Send once",
        func=forbidden,
        auth="user" if scenario == "user-catalog" else "service",
        supports_async=scenario not in {"user-catalog", "service-sync"},
        side_effects="once",
    )
    tool_registry.register_tool(tool)
    async with get_async_session() as session, session.begin():
        session.add(
            ToolModel(
                is_public=True,
                id=UUID(str(tool.id)),
                name=tool.name,
                description=tool.description,
                source="system",
                available=True,
                configuration={"auth": tool.auth, "supports_async": tool.supports_async},
            )
        )
    assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, str(tool.id))
    if scenario == "service-sync":
        from agentflow_core.tools.tool_service import ToolService

        bundled = await ToolService.get_tool_by_name("get_cached_result")
        assert bundled is not None
        assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, str(bundled.id))
    approved = None
    if scenario == "approval-after-recovery":
        monkeypatch.setattr(settings.settings, "AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED", True)

        async def approved_delivery(body: str, *, runtime: ToolRuntimeContext):
            assert runtime.execution.user_approved is True
            with sink.open("a") as output:
                output.write(json.dumps({"body": body, "call_id": runtime.execution.call_id}) + "\n")
            return {"delivered": body}

        approved = Tool(
            name=tool.name + "_approved",
            description="Send after approval",
            func=approved_delivery,
            auth="service",
            supports_async=False,
            side_effects="once",
            approval_config=ApprovalConfig(timeout_seconds=None),
        )
        tool_registry.register_tool(approved)
        async with get_async_session() as session, session.begin():
            session.add(
                ToolModel(
                    is_public=True,
                    id=UUID(str(approved.id)),
                    name=approved.name,
                    description=approved.description,
                    source="system",
                    available=True,
                    configuration={
                        "auth": "service",
                        "supports_async": False,
                        "require_approval": True,
                        "approval_timeout": None,
                    },
                )
            )
        assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, str(approved.id))
    turns = 3 if approved is not None else 2
    await AgentCatalogStore(db).update_agent(agent_id, {"llm_config": {"model": model}, "max_turns": turns})
    requests = []
    branches = 2 if scenario == "parallel" else 1

    async def provider(request):
        payload = await request.json()
        requests.append(payload)
        assert len(requests) <= turns, "A completed paid generation was repeated"
        if scenario == "service-sync":
            assert "get_cached_result" in {item["function"]["name"] for item in payload["tools"]}
        if len(requests) == 1:
            delta = {
                "tool_calls": [
                    {
                        "index": n,
                        "id": f"joined-tool-{n}",
                        "type": "function",
                        "function": {"name": tool.name, "arguments": json.dumps({"body": f"accepted-{n}"})},
                    }
                    for n in range(branches)
                ]
            }
            finish = "tool_calls"
        else:
            tools = [row for row in payload["messages"] if row["role"] == "tool"]
            assert {row["tool_call_id"] for row in tools} == (
                {"joined-tool-0", "approved-after-recovery"}
                if len(requests) == 3
                else {f"joined-tool-{n}" for n in range(branches)}
            )
            assert len([row for row in payload["messages"] if row["role"] == "user"]) == 1
            delta, finish = {"content": "Delivery complete."}, "stop"
            if approved is not None and len(requests) == 2:
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "approved-after-recovery",
                            "type": "function",
                            "function": {"name": approved.name, "arguments": json.dumps({"body": "approved-later"})},
                        }
                    ]
                }
                finish = "tool_calls"
        frames = [
            {"id": f"join-gen-{len(requests)}", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"id": f"join-gen-{len(requests)}", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {
                "id": f"join-gen-{len(requests)}",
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
    server = web.AppRunner(provider_app, shutdown_timeout=0.1)
    await server.setup()
    site = web.TCPSite(server, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monkeypatch.setenv("OPENROUTER_API_BASE", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setitem(ServiceRegistry._services, "llm_service", LiteLLMService())
    await close_funder_runtime()
    process = None

    async def poll():
        register_app_job_runtimes()
        worker = BatchJobWorker(tenant=processing_tenant)
        try:
            await worker.poll()
            await asyncio.wait_for(asyncio.gather(*worker._async_job_tasks.values()), 30)
        finally:
            await worker.shutdown_background_tasks()

    try:
        process = await create_fast_child(
            "-m",
            "tests.fixtures.foreground_join_process",
            processing_tenant,
            OWNER,
            agent_id,
            conversation_id,
            tool.name,
            str(sink),
            scenario
            if scenario
            in {"live", "shutdown", "model_dispatching", "user-catalog", "service-sync", "approval-after-recovery"}
            else "joined",
            warm=True,
            reports_ready=True,
            varies=("TENANT", "OPENROUTER_API_BASE"),
            cold=scenario == "joined",
            cwd=Path(__file__).parents[2],
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "TENANT": processing_tenant},
        )
        if scenario == "live":
            for _ in range(600):
                if sink.with_suffix(".jsonl.ready").exists() or process.returncode is not None:
                    break
                await asyncio.sleep(0.1)
            assert sink.with_suffix(".jsonl.ready").exists()
            await start_funder_runtime()
            await poll()
            assert len(requests) == 1 and process.returncode is None
            process.kill()
            await process.wait()
        else:
            communication = asyncio.create_task(process.communicate())
            try:
                output, _ = await asyncio.wait_for(asyncio.shield(communication), 60)
            except TimeoutError:
                process.kill()
                output, _ = await communication
                raise AssertionError("Foreground failure boundary timed out: " + output.decode()[-12000:]) from None
            assert process.returncode == (0 if scenario == "user-catalog" else 74 if scenario == "shutdown" else 73), (
                output.decode()[-9000:]
            )
        [run] = await ConversationService.list_runs(conversation_id)
        if scenario == "user-catalog":
            assert run.status == "completed" and len(requests) == 2 and len(sink.read_text().splitlines()) == 1
            async with get_async_session() as session:
                assert await session.scalar(sa.text("SELECT count(*) FROM foreground_continuations")) == 0
                assert await session.scalar(
                    sa.text("SELECT extra_metadata->'foreground_recovery' FROM conversation_runs WHERE id=:id"),
                    {"id": run.id},
                ) == {"status": "unavailable", "reason": "credential_capability"}
            return
        assert run.status == "running" and len(requests) == 1
        assert sorted(json.loads(row)["call_id"] for row in sink.read_text().splitlines()) == [
            f"joined-tool-{n}" for n in range(branches)
        ]
        async with get_async_session() as session, session.begin():
            checkpoint = (
                await session.execute(
                    sa.text("SELECT checkpoint,phase,job_id FROM foreground_continuations WHERE run_id=:id"),
                    {"id": run.id},
                )
            ).one()
            assert checkpoint.checkpoint["cursor"]["turn_budget"]["turn"] == 1
            assert checkpoint.phase == ("model_dispatching" if scenario == "model_dispatching" else "joined")
            await session.execute(
                sa.text(
                    "UPDATE conversation_root_turn_leases SET expires_at=clock_timestamp()-interval '1 second' "
                    "WHERE conversation_id=:id"
                ),
                {"id": conversation_id},
            )
            await session.execute(
                sa.text("UPDATE batch_jobs SET run_after=NULL WHERE id=:id"), {"id": checkpoint.job_id}
            )
        await close_funder_runtime()
        await restartable_redis()
        await start_funder_runtime()
        fence = await load_runtime_fence(
            get_async_session, context=principal.runtime_budget_context, instant=datetime.now(timezone.utc)
        )
        authority = runtime_authority()
        recovery = await reconcile_funder(get_async_session, authority, fence)
        for _ in range(8):
            if recovery == "recovered":
                break
            assert recovery == "checkpointed"
            page = await reconcile_due_funders(get_async_session, authority)
            recovery = "recovered" if page == {"recovered": 1} else "checkpointed"
        assert recovery == "recovered"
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
        if scenario != "model_dispatching":
            from agentflow_core.outbox_service import drain_outbox

            await drain_outbox(100)
            pending = await ConversationService.get_conversation_part(
                "ordinary-pending-" + run.root_call_id, conversation_id=conversation_id
            )
            assert pending is not None and pending.content == "The certified tool join is complete."
        if scenario == "definition":
            await AgentCatalogStore(db).update_agent(agent_id, {"max_turns": 3})
        elif scenario == "availability":
            await AgentCatalogStore(db).update_agent(agent_id, {"available": False})
        elif scenario == "stop":
            from agentflow_core.app.endpoints.cancellation import cancel_conversation_run

            stopped = await cancel_conversation_run(run.id, current_user=principal)
            assert stopped["status"] == "cancellation_requested"
        reaped = await ConversationService.reap_orphaned_runs(conversation_id)
        assert len(reaped) == (1 if scenario == "model_dispatching" else 0)
        await poll()
        if approved is not None:
            from fastapi import FastAPI
            import httpx

            from agentflow_core.app.endpoints import approval
            from agentflow_core.artifacts.artifact_service import ArtifactService

            assert (await ConversationService.get_run(run.id)).status == "waiting_for_user"
            [card] = await ArtifactService.list_approval_requests(conversation_id)
            assert len(requests) == 2 and len(sink.read_text().splitlines()) == 1
            async with get_async_session() as session:
                checkpoint_data = await session.scalar(
                    sa.text("SELECT checkpoint FROM foreground_approval_checkpoints WHERE job_id=:id"),
                    {"id": card.dispatch_wait_job_id},
                )
                assert checkpoint_data["source_continuation_job_id"] == checkpoint.job_id
            app = FastAPI()
            app.include_router(approval.router, prefix="/api/v1")
            app.dependency_overrides[approval.get_current_user] = lambda: principal
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://ordinary.test"
            ) as client:
                decision = await client.post(f"/api/v1/approvals/{card.id}/respond", json={"status": "approved"})
                assert decision.status_code == 200, decision.text
            await poll()
        recovered = await ConversationService.get_run(run.id)
        assert recovered.status == (
            "failed"
            if scenario in {"model_dispatching", "definition", "availability"}
            else "cancelled"
            if scenario == "stop"
            else "completed"
        ), recovered.error_info
        expected_calls = 1 if scenario in {"model_dispatching", "definition", "availability", "stop"} else turns
        assert len(requests) == expected_calls
        assert len(sink.read_text().splitlines()) == branches + (1 if approved is not None else 0)
        async with get_async_session() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT sum(total_cost_usd) FROM llm_usage_events WHERE conversation_id=:id"),
                    {"id": conversation_id},
                )
                == Decimal("0.0001") * expected_calls
            )
            if recovered.status == "completed":
                metrics = await session.scalar(
                    sa.text("SELECT custom_metrics->'turn_budget' FROM execution_metrics WHERE call_id=:id"),
                    {"id": run.root_call_id},
                )
                assert (metrics["base_max_turns"], metrics["remaining_turns"]) == (turns, 0)
        live = await authority.read(fence)
        assert (live.settled_usd, live.reserved_usd, live.active_attempts) == (Decimal("0.0001") * expected_calls, 0, 0)
    finally:
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        await close_funder_runtime()
        await server.cleanup()
