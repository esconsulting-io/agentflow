"""A separate process drains accepted Lab work with the selected Council catalog."""

import asyncio
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

from app.job_runtimes import register_app_job_runtimes
from framework.agent_catalog.shared_registry import set_agent_registry
from framework.agents.agent_factory import AgentFactory
from framework.batch.job_store import get_status
from framework.bootstrap.database_registry import DatabaseBackedRegistry
from framework.budget.funder_runtime import close_funder_runtime, start_funder_runtime
from framework.database.connection import close_database, tenant_context
from framework.llm.providers import litellm_transport
from framework.utils.async_tasks import drain_background_tasks
from framework.workers.batch_worker import BatchJobWorker
from tests.fixtures.fast_child import report_ready


async def probe(tenant: str, job_id: str, expected_dispatches: int) -> None:
    calls = []

    async def provider(**kwargs):
        assert any(tool.get("name") == "model_council" for tool in kwargs["tools"])
        calls.append(kwargs)

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_{uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Accepted Council catalog.")
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    litellm_transport.litellm.aresponses = provider
    worker = BatchJobWorker(tenant=tenant)
    report_ready()
    try:
        await start_funder_runtime()
        async with tenant_context(tenant):
            set_agent_registry(DatabaseBackedRegistry())
            register_app_job_runtimes()
            await worker.poll()
            tasks = tuple(worker._async_job_tasks.values())
            assert tasks, "Cold worker did not discover the accepted job"
            await asyncio.wait_for(asyncio.gather(*tasks), 30)
            await drain_background_tasks(timeout=5)
            status = await get_status(job_id)
            assert status is not None and status["status"] == "completed", status
            assert AgentFactory.is_registered("ModelCouncilAgent")
        assert len(calls) == expected_dispatches
    finally:
        await worker.shutdown_background_tasks()
        await close_funder_runtime()
        await close_database()
    print(json.dumps({"dispatches": len(calls), "job": "completed", "council": "selected"}))


if __name__ == "__main__":
    asyncio.run(probe(sys.argv[1], sys.argv[2], int(sys.argv[3])))
