"""A paid nested turn resumes its accepted stack after its original owners disappear."""

import asyncio
from decimal import Decimal
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from aiohttp import web
from fastapi import FastAPI
import httpx
import pytest
import sqlalchemy as sa

from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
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


@pytest.mark.protected_behavior("foreground-approval-frame-authority")
@pytest.mark.parametrize(
    "scenario",
    [
        "restart",
        "deep",
        "successor",
        "definition",
        "relationship",
        "inherited",
        "internal-proxy",
        "service-sync",
        "parallel-tools",
        "parallel-children",
        "user-token",
        "user-selected",
    ],
)
async def test_nested_approval_restores_child_then_parent_after_worker_and_redis_loss(
    chat,  # noqa: F811
    restartable_redis,  # noqa: F811
    processing_tenant,
    monkeypatch,
    tmp_path,  # noqa: F811
    scenario,
):
    from agentflow_core.agents.configuration_service import AgentConfigurationService
    from agentflow_core.app.endpoints import approval, conversations, execution, runs, shared
    from agentflow_core.app.job_runtimes import register_app_job_runtimes
    from agentflow_core.approval_config import ApprovalConfig
    from agentflow_core.artifacts.artifact_service import ArtifactService
    from agentflow_core.batch.async_job_recovery import recover_stale_async_jobs
    from agentflow_core.batch.job_store import get_status
    from agentflow_core.budget.funder_runtime import close_funder_runtime, start_funder_runtime
    from agentflow_core.config import settings
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.database.connection import get_async_session, get_database
    from agentflow_core.database.migration_models import ToolModel
    from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
    from agentflow_core.llm.litellm_service import LiteLLMService
    from agentflow_core.models.agent_models import AgentConfig
    from agentflow_core.tools.approval_manager import get_approval_manager
    from agentflow_core.tools.registry import tool_registry
    from agentflow_core.tools.runtime_context import ToolRuntimeContext
    from agentflow_core.tools.tool import Tool
    from agentflow_core.utils.service_registry import ServiceRegistry
    from agentflow_core.workers.batch_worker import BatchJobWorker
    from tests.fixtures.internal_proxy import configure_test_internal_proxy
    from tests.fixtures.principals import authenticated_principal_fixture

    client, agent_id, conversation_id = chat
    db = await get_database()

    principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=processing_tenant)
    configure_test_internal_proxy(monkeypatch)
    for flag in (
        "AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED",
        "AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED",
        "AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED",
    ):
        monkeypatch.setattr(settings.settings, flag, True)
    model = "openrouter/anthropic/claude-sonnet-4.6"
    monkeypatch.setenv("OPENROUTER_API_KEY", "local-nested-key")
    sink = tmp_path / "deliveries.jsonl"
    requests = []

    async def deliver(body: str, *, runtime: ToolRuntimeContext):
        assert runtime.execution.user_approved is True
        assert runtime.identity.user_id == OWNER
        if scenario == "internal-proxy":
            from agentflow_core.context.tool_context import get_auth_principal, get_bearer_token

            assert get_auth_principal().token_use == "internal_proxy"
            assert get_bearer_token() is None
        with sink.open("a") as output:
            output.write(json.dumps({"body": body, "call_id": runtime.execution.call_id}) + "\n")
        return {"delivered": body}

    tool = Tool(
        name="nested_send_" + uuid4().hex[:8],
        description="Send once after approval",
        func=deliver,
        auth="user"
        if scenario in {"user-token", "user-selected"}
        else "internal"
        if scenario == "internal-proxy"
        else "service",
        supports_async=scenario not in {"user-token", "user-selected", "service-sync"},
        side_effects="once",
        approval_config=ApprovalConfig(timeout_seconds=None),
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
                configuration={
                    "auth": tool.auth,
                    "supports_async": tool.supports_async,
                    "require_approval": True,
                    "approval_timeout": None,
                },
            )
        )
    if scenario == "inherited":
        child = await AgentDefinitionStore(db).get_agent_by_name("DefaultSubAgent")
        assert child is not None
        async with get_async_session() as session, session.begin():
            await AgentCatalogStore(db).update_agent_configuration_in_session(
                session,
                child.id,
                {"llm_config": {"model": model}, "max_turns": 2},
                admin_settings_update=True,
            )
        assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, str(tool.id))
    else:
        child = await AgentCatalogStore(db).create_agent(
            AgentConfig(
                id="nested-child-" + uuid4().hex,
                name="NestedChild" + uuid4().hex[:8],
                is_system_agent=False,
                llm_config={"model": model},
                max_turns=3 if scenario == "successor" else 2,
            )
        )
        assert await AgentCatalogStore(db).assign_tool_to_agent(child.id, str(tool.id))
    await AgentConfigurationService.assign_sub_agent(agent_id, child.id)
    if scenario in {"parallel-tools", "user-selected"}:
        assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, str(tool.id))
    delegates = [(child, "nested-child-call")]
    if scenario == "deep":
        grandchild = await AgentCatalogStore(db).create_agent(
            AgentConfig(
                id="nested-grandchild-" + uuid4().hex,
                name="NestedGrandchild" + uuid4().hex[:8],
                is_system_agent=False,
                llm_config={"model": model},
                max_turns=2,
            )
        )
        assert await AgentCatalogStore(db).assign_tool_to_agent(grandchild.id, str(tool.id))
        await AgentConfigurationService.assign_sub_agent(child.id, grandchild.id)
        delegates.append((grandchild, "nested-grandchild-call"))
    dispatches = [
        (delegate.name, {"message": "Send the accepted delivery.", "blocking": True}, call_id)
        for delegate, call_id in delegates
    ] + [(tool.name, {"body": "accepted"}, "nested-approved-tool")]
    dispatch_count = len(dispatches)
    expected_requests = dispatch_count * 2 + (1 if scenario == "successor" else 0)
    if scenario == "parallel-tools":
        expected_requests = 2
    elif scenario == "parallel-children":
        expected_requests = 6
    elif scenario == "user-selected":
        expected_requests = 0
    expected_charge = Decimal("0.0001") * expected_requests
    await AgentCatalogStore(db).update_agent(agent_id, {"llm_config": {"model": model}, "max_turns": 2})
    await shared.get_agent_registry().invalidate_cache(agent_id)

    async def provider(request):
        payload = await request.json()
        requests.append(payload)
        n = len(requests)
        assert n <= expected_requests, "A completed model request was repeated"
        scripted_call = (
            dispatches[n - 1]
            if n <= dispatch_count
            else (tool.name, {"body": "accepted-again"}, "nested-approved-tool-2")
            if scenario == "successor" and n == 3
            else None
        )
        scripted_calls = [scripted_call] if scripted_call is not None else []
        if scenario == "parallel-tools":
            scripted_calls = (
                [(tool.name, {"body": "accepted"}, f"unsupported-tool-{branch}") for branch in ("one", "two")]
                if n == 1
                else []
            )
        elif scenario == "parallel-children":
            is_root = child.name in {entry["function"]["name"] for entry in payload["tools"]}
            has_results = any(row["role"] == "tool" for row in payload["messages"])
            if has_results:
                scripted_calls = []
            elif is_root:
                scripted_calls = [
                    (child.name, {"message": f"branch-{branch}", "blocking": True}, f"unsupported-child-{branch}")
                    for branch in ("one", "two")
                ]
            else:
                branch = "one" if "branch-one" in json.dumps(payload["messages"]) else "two"
                scripted_calls = [(tool.name, {"body": "accepted"}, f"unsupported-leaf-{branch}")]
        if scripted_calls:
            delta = {
                "tool_calls": [
                    {
                        "index": index,
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(arguments),
                        },
                    }
                    for index, (name, arguments, call_id) in enumerate(scripted_calls)
                ]
            }
            finish = "tool_calls"
        else:
            delta = {"content": "Root delivery complete." if n == expected_requests else "Child delivery complete."}
            finish = "stop"
        frames = [
            {"id": f"nested-gen-{n}", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"id": f"nested-gen-{n}", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {
                "id": f"nested-gen-{n}",
                "choices": [],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                    "cost": 0.0001,
                },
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
    await start_funder_runtime()
    app = FastAPI()
    for router in (execution.router, approval.router, conversations.router, runs.router):
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[execution.get_current_principal] = lambda: principal
    app.dependency_overrides[approval.get_current_user] = lambda: principal
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal
    app.dependency_overrides[resolve_conversation_principal] = lambda: principal
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nested.test") as client:
            response = await asyncio.wait_for(
                client.post(
                    f"/api/v1/agents/{agent_id}/chat",
                    headers={"Authorization": "Bearer ephemeral-approval-fixture"},
                    json={
                        "conversation_id": conversation_id,
                        "message": "Delegate the delivery.",
                        "message_id": "nested-message-" + uuid4().hex,
                        "stream": True,
                        "max_turns": 2,
                        "selected_tools": [child.name, tool.name]
                        if scenario == "inherited"
                        else [tool.name]
                        if scenario in {"parallel-tools", "user-selected"}
                        else [child.name],
                    },
                ),
                20,
            )
            assert response.status_code == 200, response.text
            if scenario == "user-selected":
                [run] = await ConversationService.list_runs(conversation_id)
                assert run.status == "failed" and run.error_info["error_type"] == "DURABLE_APPROVAL_UNSUPPORTED"
                assert requests == [] and not sink.exists()
                assert await ArtifactService.list_approval_requests(conversation_id) == []
                return
            if scenario in {"parallel-tools", "parallel-children", "user-token"}:
                assert await ArtifactService.list_approval_requests(conversation_id) == []
                [run] = await ConversationService.list_runs(conversation_id)
                assert run.status == "completed" and not sink.exists() and len(requests) == expected_requests
                refused = [
                    row["tool_call_id"]
                    for payload in requests
                    for row in payload["messages"]
                    if row["role"] == "tool" and "DURABLE_APPROVAL_UNSUPPORTED" in json.dumps(row["content"])
                ]
                expected_refusals = (
                    [f"unsupported-tool-{branch}" for branch in ("one", "two")]
                    if scenario == "parallel-tools"
                    else [f"unsupported-leaf-{branch}" for branch in ("one", "two")]
                    if scenario == "parallel-children"
                    else ["nested-approved-tool"]
                )
                assert sorted(refused) == sorted(expected_refusals)
                assert get_approval_manager().pending_requests == {} and get_approval_manager().response_futures == {}
                async with get_async_session() as session:
                    assert (
                        await session.scalar(
                            sa.text("SELECT count(*) FROM foreground_approval_checkpoints WHERE run_id=:id"),
                            {"id": run.id},
                        )
                        == 0
                    )
                    assert (
                        await session.scalar(
                            sa.text("SELECT sum(total_cost_usd) FROM llm_usage_events WHERE conversation_id=:id"),
                            {"id": conversation_id},
                        )
                        == expected_charge
                    )
                return
            [card] = await ArtifactService.list_approval_requests(conversation_id)
            [run] = await ConversationService.list_runs(conversation_id)
            assert card.dispatch_wait_job_id is not None
            assert run.status == "waiting_for_user" and len(requests) == dispatch_count and not sink.exists(), {
                "run": run.error_info,
                "events": response.text[-20000:],
            }
            async with get_async_session() as session:
                checkpoint = await session.scalar(
                    sa.text("SELECT checkpoint FROM foreground_approval_checkpoints WHERE job_id=:id"),
                    {"id": card.dispatch_wait_job_id},
                )
            leaf = checkpoint["agent_continuation"]
            assert "ephemeral-approval-fixture" not in json.dumps(checkpoint)
            cursor = leaf
            for delegate, call_id in reversed(delegates):
                assert cursor["invocation"]["call_id"] == call_id and cursor["turn_budget"]["turn"] == 1
                assert cursor["invocation"]["definition"]["agent_id"] == delegate.id
                cursor = cursor["parent"]
            assert cursor["invocation"]["call_id"] == run.root_call_id and cursor["turn_budget"]["turn"] == 1
            assert cursor["parent"] is None
            assert checkpoint["tool_assignment_agent_id"] == (
                agent_id if scenario == "inherited" else delegates[-1][0].id
            )
            decision = await client.post(f"/api/v1/approvals/{card.id}/respond", json={"status": "approved"})
            assert decision.status_code == 200, decision.text
            if scenario in {"definition", "relationship"}:
                if scenario == "definition":
                    await AgentCatalogStore(db).update_agent(agent_id, {"max_turns": 3})
                else:
                    await AgentConfigurationService.unassign_sub_agent(agent_id, child.id)
                register_app_job_runtimes()
                worker = BatchJobWorker(tenant=processing_tenant)
                try:
                    await worker.poll()
                    await asyncio.wait_for(asyncio.gather(*worker._async_job_tasks.values()), 30)
                finally:
                    await worker.shutdown_background_tasks()
                refused = await ConversationService.get_run(run.id)
                assert refused.status == "failed" and refused.error_info["error_type"] == "PermissionError"
                assert (await get_status(card.dispatch_wait_job_id))["status"] == "completed"
                assert not sink.exists() and len(requests) == 2
                return
            process = await create_fast_child(
                "-m",
                "tests.fixtures.foreground_step_process",
                card.dispatch_wait_job_id,
                processing_tenant,
                OWNER,
                tool.name,
                str(sink),
                "prepared",
                warm=True,
                reports_ready=True,
                varies=("TENANT", "OPENROUTER_API_BASE"),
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
            assert process.returncode == 73, output.decode()[-6000:]
            assert not sink.exists() and len(requests) == dispatch_count
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text(
                        "UPDATE batch_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:id"
                    ),
                    {"id": card.dispatch_wait_job_id},
                )
                await session.execute(
                    sa.text(
                        "UPDATE conversation_root_turn_leases SET expires_at=clock_timestamp()-interval '1 second' "
                        "WHERE conversation_id=:id"
                    ),
                    {"id": conversation_id},
                )
            await close_funder_runtime()
            await restartable_redis()
            await start_funder_runtime()
            from datetime import datetime, timezone

            from agentflow_core.budget.funder_reconciliation import reconcile_due_funders, reconcile_funder
            from agentflow_core.budget.funder_runtime import load_runtime_fence, runtime_authority
            from agentflow_core.budget.user_reconciliation import reconcile_users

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
                assert page in ({"recovered": 1}, {"checkpointed": 1})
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
            get_approval_manager.cache_clear()
            assert await recover_stale_async_jobs(processing_tenant) == 1
            register_app_job_runtimes()
            worker = BatchJobWorker(tenant=processing_tenant)
            try:
                await worker.poll()
                await asyncio.wait_for(asyncio.gather(*worker._async_job_tasks.values()), 30)
            finally:
                await worker.shutdown_background_tasks()
            if scenario == "successor":
                [second] = [
                    item for item in await ArtifactService.list_approval_requests(conversation_id) if item.id != card.id
                ]
                assert (await ConversationService.get_run(run.id)).status == "waiting_for_user"
                assert len(requests) == 3 and len(sink.read_text().splitlines()) == 1
                decision = await client.post(f"/api/v1/approvals/{second.id}/respond", json={"status": "approved"})
                assert decision.status_code == 200, decision.text
                successor = BatchJobWorker(tenant=processing_tenant)
                try:
                    await successor.poll()
                    await asyncio.wait_for(asyncio.gather(*successor._async_job_tasks.values()), 30)
                finally:
                    await successor.shutdown_background_tasks()
                assert (await get_status(second.dispatch_wait_job_id))["status"] == "completed"
            assert (await get_status(card.dispatch_wait_job_id))["status"] == "completed"
            assert (await ConversationService.get_run(run.id)).status == "completed"
            expected_effects = [{"body": "accepted", "call_id": "nested-approved-tool"}]
            if scenario == "successor":
                expected_effects.append({"body": "accepted-again", "call_id": "nested-approved-tool-2"})
            assert [json.loads(row) for row in sink.read_text().splitlines()] == expected_effects
            assert len(requests) == expected_requests
            assert [
                len([row for row in payload["messages"] if row["role"] == "user"])
                for payload in requests[dispatch_count:]
            ] == [1] * (expected_requests - dispatch_count)

            def message_text(content):
                return content if isinstance(content, str) else "".join(block["text"] for block in content)

            [child_result] = [row for row in requests[dispatch_count]["messages"] if row["role"] == "tool"]
            assert child_result["tool_call_id"] == "nested-approved-tool"
            assert json.loads(message_text(child_result["content"])) == {"delivered": "accepted"}
            for payload, (_delegate, call_id) in zip(requests[-len(delegates) :], reversed(delegates), strict=True):
                [parent_result] = [row for row in payload["messages"] if row["role"] == "tool"]
                assert parent_result["tool_call_id"] == call_id
                assert "Child delivery complete." in message_text(parent_result["content"])
                child_request = build_execution_part_id(conversation_id, call_id)
                child_response = await ConversationService.get_conversation_part(
                    build_execution_response_part_id(child_request),
                    conversation_id=conversation_id,
                )
                assert child_response.status == "completed"
            async with get_async_session() as session:
                assert (
                    await session.scalar(
                        sa.text("SELECT sum(total_cost_usd) FROM llm_usage_events WHERE conversation_id=:id"),
                        {"id": conversation_id},
                    )
                    == expected_charge
                )
                metrics = (
                    await session.execute(
                        sa.text(
                            "SELECT call_id,custom_metrics->'turn_budget' AS budget FROM execution_metrics "
                            "WHERE call_id=ANY(CAST(:ids AS text[]))"
                        ),
                        {"ids": [run.root_call_id, *[call_id for _, call_id in delegates]]},
                    )
                ).all()
                assert {
                    row.call_id: (row.budget["base_max_turns"], row.budget["remaining_turns"]) for row in metrics
                } == {
                    call_id: (3 if scenario == "successor" and call_id == "nested-child-call" else 2, 0)
                    for call_id in [run.root_call_id, *[call_id for _, call_id in delegates]]
                }
            live = await authority.read(fence)
            assert (live.settled_usd, live.reserved_usd, live.active_attempts) == (expected_charge, 0, 0)
    finally:
        await close_funder_runtime()
        await server.cleanup()
