"""Run an actual paid HTTP root and lose its process at a committed join boundary."""

import asyncio
import json
import os
from pathlib import Path
import sys

from fastapi import FastAPI
import httpx
import pytest

from agentflow_core.agents import foreground_continuations
from agentflow_core.app.endpoints import execution, shared
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.budget.funder_runtime import start_funder_runtime
from agentflow_core.bundled.agents import register_agent_implementations
from agentflow_core.config import settings
from agentflow_core.database.connection import get_async_session, tenant_context
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import ToolRuntimeContext
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.outbox_handlers import register_default_outbox_handlers
from tests.fixtures.fast_child import report_ready
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.principals import authenticated_principal_fixture


async def main():
    tenant, user, agent_id, conversation_id, tool_name, sink_path, phase = sys.argv[1:]
    patch = pytest.MonkeyPatch()
    configure_test_internal_proxy(patch)
    send = httpx.AsyncClient.send

    async def local_only(client, request, **kwargs):
        if request.url.host not in {"127.0.0.1", "localhost", "::1", "root.test"}:
            raise AssertionError(f"External provider HTTP blocked: {request.url.host}")
        return await send(client, request, **kwargs)

    patch.setattr(httpx.AsyncClient, "send", local_only)
    settings.settings.AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED = True
    settings.settings.AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED = phase == "approval-after-recovery"
    register_agent_implementations()
    register_default_outbox_handlers()
    ServiceRegistry._services["llm_service"] = LiteLLMService()
    shared.set_agent_registry(DatabaseBackedRegistry())
    report_ready()

    async def deliver(body: str, *, runtime: ToolRuntimeContext):
        with Path(sink_path).open("a") as output:
            output.write(json.dumps({"body": body, "call_id": runtime.execution.call_id}) + "\n")
        return {"delivered": body}

    tool_registry.register_tool(
        Tool(
            name=tool_name,
            description="Send once",
            func=deliver,
            auth="user" if phase == "user-catalog" else "service",
            supports_async=phase not in {"user-catalog", "service-sync"},
            side_effects="once",
        )
    )
    save = foreground_continuations.save_foreground_join
    if phase == "approval-after-recovery":
        from agentflow_core.approval_config import ApprovalConfig

        tool_registry.register_tool(
            Tool(
                name=tool_name + "_approved",
                description="Send after approval",
                func=deliver,
                auth="service",
                supports_async=False,
                side_effects="once",
                approval_config=ApprovalConfig(timeout_seconds=None),
            )
        )
    begin = foreground_continuations.begin_foreground_model_dispatch

    async def save_and_lose(*args, **kwargs):
        await save(*args, **kwargs)
        if phase in {"joined", "live", "shutdown", "service-sync", "approval-after-recovery"}:
            from agentflow_core.execution_contract import HANDLER_RECORD_AGENT_REASONING_SEGMENT
            from agentflow_core.outbox_service import enqueue_outbox

            context = args[0]
            await enqueue_outbox(
                HANDLER_RECORD_AGENT_REASONING_SEGMENT,
                {
                    "conversation_id": context.conversation_id,
                    "call_id": context.call_id,
                    "root_call_id": context.call_id,
                    "parent_call_id": None,
                    "content": "The certified tool join is complete.",
                    "seq": context.next_seq(),
                    "part_id": "ordinary-pending-" + context.call_id,
                    "extra_metadata": {},
                },
                apply_inline=False,
            )
        if phase == "shutdown":
            raise asyncio.CancelledError
        if phase in {"joined", "service-sync", "approval-after-recovery"}:
            os._exit(73)
        if phase == "live":
            Path(sink_path + ".ready").touch()
            await asyncio.Event().wait()

    async def begin_and_lose(context):
        await begin(context)
        import sqlalchemy as sa

        async with get_async_session() as session:
            saved = await session.scalar(sa.text("SELECT count(*) FROM foreground_continuations"))
        if saved and phase == "model_dispatching":
            os._exit(73)

    patch.setattr(foreground_continuations, "save_foreground_join", save_and_lose)
    patch.setattr(foreground_continuations, "begin_foreground_model_dispatch", begin_and_lose)
    app = FastAPI()
    app.include_router(execution.router, prefix="/api/v1")
    app.dependency_overrides[execution.get_current_principal] = lambda: authenticated_principal_fixture(
        user_id=user, tenant_name=tenant
    )
    async with tenant_context(tenant):
        await start_funder_runtime()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://root.test") as client:
            response = await client.post(
                f"/api/v1/agents/{agent_id}/chat",
                headers={"Authorization": "Bearer ephemeral-ordinary-user"},
                json={
                    "conversation_id": conversation_id,
                    "message": "Deliver the accepted payload.",
                    "message_id": "ordinary-join-message",
                    "stream": True,
                    "max_turns": 3 if phase == "approval-after-recovery" else 2,
                    "selected_tools": [tool_name, tool_name + "_approved"]
                    if phase == "approval-after-recovery"
                    else [tool_name, "get_cached_result"]
                    if phase == "service-sync"
                    else [tool_name],
                },
            )
            if phase == "shutdown":
                from agentflow_core.conversation_management.conversation_service import ConversationService

                [run] = await ConversationService.list_runs(conversation_id)
                assert run.status == "running", run.error_info
                os._exit(74)  # Cleanup already ran; preserve its resulting durable state for the successor.
            if phase == "user-catalog":
                from agentflow_core.conversation_management.conversation_service import ConversationService

                [run] = await ConversationService.list_runs(conversation_id)
                assert run.status == "completed", run.error_info
                os._exit(0)
            raise AssertionError(f"Join boundary was not reached: {response.status_code} {response.text[-6000:]}")


if __name__ == "__main__":
    asyncio.run(main())
