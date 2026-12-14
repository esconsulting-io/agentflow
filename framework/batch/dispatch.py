"""Contract for immediate dispatch of already committed jobs.

The framework binds this entry point before loading any producers. Durable job
recovery remains the batch worker's responsibility.
"""

from typing import Any, Protocol


class JobProcessor(Protocol):
    async def __call__(
        self, job_id: str, *, request_payload: dict[str, Any], tenant_id: str | None, user_id: str | None
    ) -> None: ...


process_async_job: JobProcessor
