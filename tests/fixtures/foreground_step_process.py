"""Disposable real worker process stopped at a committed foreground phase."""

import asyncio
import json
import os
from pathlib import Path
import sys

import pytest

from agentflow_core.app import foreground_approval_runtime as runtime_module
from agentflow_core.app.job_runtimes import register_app_job_runtimes
from agentflow_core.bundled.agents import register_agent_implementations
from agentflow_core.config import settings
from agentflow_core.database.connection import tenant_context
from agentflow_core.streaming.run_event_journal import RunEventJournal
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import ToolRuntimeContext
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.fixtures.fast_child import report_ready
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.utils.mock_services import MockLLMService


async def main() -> None:
    job_id, tenant, user_id, tool_name, sink_path, phase = sys.argv[1:]
    settings.settings.AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED = True
    configure_test_internal_proxy(pytest.MonkeyPatch())
    register_agent_implementations()
    ServiceRegistry._services["llm_service"] = MockLLMService()
    report_ready()

    async def deliver(body: str, *, runtime: ToolRuntimeContext):
        assert runtime.execution.user_approved is True
        with Path(sink_path).open("a") as output:
            output.write(json.dumps({"body": body, "call_id": runtime.execution.call_id}) + "\n")
        if phase == "tool_dispatching":
            os._exit(73)
        return {"delivered": body}

    tool_registry.register_tool(
        Tool(
            name=tool_name,
            description="Send once after approval",
            func=deliver,
            auth="service",
            supports_async=True,
            side_effects="once",
        )
    )
    advance = runtime_module.advance_foreground_step

    async def crash_after_commit(job_id, *, phase: str):
        await advance(job_id, phase=phase)
        if phase == sys.argv[-1] and phase != "tool_dispatching":
            os._exit(73)  # Deliberately bypass Python cleanup, just like losing the worker.

    async def crash_before_journal(self, **kwargs):
        os._exit(73)

    runtime_module.advance_foreground_step = crash_after_commit
    if phase == "prepared":
        RunEventJournal.recover = crash_before_journal
    register_app_job_runtimes()
    async with tenant_context(tenant):
        worker = BatchJobWorker(tenant=tenant)
        await worker.poll()
        await asyncio.gather(*worker._async_job_tasks.values())
    raise AssertionError("The selected foreground failure boundary was not reached")


if __name__ == "__main__":
    asyncio.run(main())
