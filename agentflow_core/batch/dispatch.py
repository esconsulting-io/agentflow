"""Contract for immediate dispatch of already committed jobs.

Durable job recovery remains the batch worker's responsibility.
"""

import importlib
from typing import Any, Protocol


class JobProcessor(Protocol):
    async def __call__(
        self, job_id: str, *, request_payload: dict[str, Any], tenant_id: str | None, user_id: str | None
    ) -> None: ...


async def _process_async_job(
    job_id: str, *, request_payload: dict[str, Any], tenant_id: str | None, user_id: str | None
) -> None:
    # Enqueue and status reads must not start the agent runtime.
    processor: JobProcessor = importlib.import_module("agentflow_core.workers.agent_jobs").process_async_job
    await processor(job_id, request_payload=request_payload, tenant_id=tenant_id, user_id=user_id)


process_async_job: JobProcessor = _process_async_job
