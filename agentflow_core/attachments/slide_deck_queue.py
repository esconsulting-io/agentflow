"""Enqueue a PowerPoint for processing without importing the worker."""

from framework.batch.job_store import create_job
from framework.database.connection import tenant_context
from framework.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from framework.job_admission import JobMetadata

OPERATION = "slide_deck_prepare"


async def enqueue_slide_deck(file_id: str, *, tenant: str, user_id: str | None) -> None:
    async with tenant_context(tenant):
        # Upload jobs are keyed by file, independently of any conversation or tool call.
        await create_job(
            f"{OPERATION}_{file_id}",
            user_id,
            [],
            JobMetadata(
                operation=OPERATION,
                idempotency_key=f"{OPERATION}:{file_id}",
                config={"file_id": file_id},
                runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
            ),
        )
