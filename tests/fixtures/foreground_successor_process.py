"""A real approval worker killed immediately after its next durable handoff."""

import asyncio
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

import httpx
import pytest

from agentflow_core import conversation_part_store, outbox_service
from agentflow_core.app.job_runtimes import register_app_job_runtimes
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.budget.funder_runtime import start_funder_runtime
from agentflow_core.bundled.agents import register_agent_implementations
from agentflow_core.config import settings
from agentflow_core.database.connection import tenant_context
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.tools import foreground_approvals
from agentflow_core.tools.discovery import import_tool_modules
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import ToolRuntimeContext
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.fixtures.fast_child import report_ready
from tests.fixtures.internal_proxy import configure_test_internal_proxy


async def main() -> None:
    job_id, tenant, user_id, tool_name, sink_path = sys.argv[1:]
    patch = pytest.MonkeyPatch()
    send = httpx.AsyncClient.send

    async def local_only(client, request, **kwargs):
        if request.url.host not in {"127.0.0.1", "localhost", "::1"}:
            raise AssertionError(f"External provider HTTP blocked: {request.url.host}")
        return await send(client, request, **kwargs)

    patch.setattr(httpx.AsyncClient, "send", local_only)

    configure_test_internal_proxy(patch)
    settings.settings.AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED = True
    settings.settings.AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED = True
    settings.settings.AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED = True
    register_agent_implementations()
    import_tool_modules()
    report_ready()
    ServiceRegistry._services["llm_service"] = LiteLLMService()
    await start_funder_runtime()

    async def deliver(body: str, *, runtime: ToolRuntimeContext):
        assert runtime.execution.user_approved is True
        assert runtime.identity.user_id == user_id
        assert runtime.identity.user_email == "chain-owner@example.test"
        with Path(sink_path).open("a") as output:
            output.write(json.dumps({"body": body, "call_id": runtime.execution.call_id}) + "\n")
        return {"delivered": body}

    tool_registry.register_tool(
        Tool(
            name=tool_name,
            description="Send once after approval",
            func=deliver,
            auth="service",
            supports_async=True,
            side_effects="once",
            approval_config=ApprovalConfig(timeout_seconds=None),
        )
    )
    # Keep a real protected transcript intent pending across the crash.
    patch.setattr(outbox_service, "schedule_outbox_apply", lambda *_args: None)
    park = foreground_approvals.park_foreground_approval

    async def crash_after_park(job_id):
        from agentflow_core.agents.response_write_fences import bind_response_root
        from agentflow_core.database.job_control.root_turn_authority import current_root_turn
        from agentflow_core.execution_contract import HANDLER_RECORD_AGENT_REASONING_SEGMENT

        lease = current_root_turn()
        assert lease is not None
        seq = await conversation_part_store.reserve_conversation_part_seq_block(lease.authority.conversation_id)
        with bind_response_root(lease.root_call_id):
            await outbox_service.enqueue_outbox(
                HANDLER_RECORD_AGENT_REASONING_SEGMENT,
                {
                    "conversation_id": lease.authority.conversation_id,
                    "call_id": lease.root_call_id,
                    "root_call_id": lease.root_call_id,
                    "parent_call_id": None,
                    "content": "The next action awaits its own decision.",
                    "seq": seq,
                    "part_id": "reasoning_" + uuid4().hex,
                    "extra_metadata": {"show_in_timeline": False},
                },
            )
        await park(job_id)
        os._exit(73)

    patch.setattr(foreground_approvals, "park_foreground_approval", crash_after_park)

    register_app_job_runtimes()
    async with tenant_context(tenant):
        worker = BatchJobWorker(tenant=tenant)
        await worker.poll()
        await asyncio.gather(*worker._async_job_tasks.values())
        import sqlalchemy as sa

        from agentflow_core.conversation_management.conversation_service import ConversationService
        from agentflow_core.database.connection import get_async_session

        async with get_async_session() as session:
            run_id = await session.scalar(
                sa.text("SELECT run_id FROM foreground_approval_checkpoints WHERE job_id=:id"), {"id": job_id}
            )
        run = await ConversationService.get_run(run_id)
        raise AssertionError(
            {"message": "The successor handoff was not reached", "status": run.status, "error": run.error_info}
        )


if __name__ == "__main__":
    asyncio.run(main())
