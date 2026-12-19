"""A fresh worker process for the once-operation crash/restart regression."""

import asyncio
import json
import os
import sys

import httpx

from framework.database.connection import tenant_context
from framework.observability.usage_context import set_agent_id
from framework.tools.runtime_context import ToolRuntimeContext, ToolRuntimeSnapshot
from framework.tools.tool import Tool
from framework.workers import outbox_handlers  # noqa: F401 - the tool job enqueues default outbox handlers
from framework.workers.background_execution import process_tool_job
from tests.fixtures.fast_child import report_ready
from tests.fixtures.principals import set_full_context_fixture


async def main() -> None:
    tenant, conversation, agent, owner, job_id, call_id, endpoint, mode, policy = sys.argv[1:]
    report_ready()
    set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=owner)
    set_agent_id(agent)

    async def effect(*, runtime: ToolRuntimeContext):
        async with httpx.AsyncClient() as client:
            response = await client.post(endpoint, json={"idempotency_key": runtime.execution.idempotency_key})
            response.raise_for_status()
        if mode == "crash":
            os._exit(74)
        return {"performed": True}

    tool = Tool(
        name="restart_once_effect",
        description="External mutation",
        func=effect,
        auth="service",
        supports_async=True,
        side_effects=policy,
        concurrency="coordination",
    )
    async with tenant_context(tenant):
        await process_tool_job(
            job_id=job_id,
            tool_obj=tool,
            raw_args="{}",
            tool_call_id=call_id,
            tool_name=tool.name,
            conversation_id=conversation,
            message_id=None,
            parent_call_id="restart-parent",
            root_call_id="restart-parent",
            runtime_snapshot=ToolRuntimeSnapshot(memory_enabled=False, memory_policy=None),
        )
    print(json.dumps({"worker_finished": True}))


if __name__ == "__main__":
    asyncio.run(main())
