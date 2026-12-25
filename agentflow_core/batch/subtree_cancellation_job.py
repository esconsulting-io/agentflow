"""Run a durable subtree-cancellation job through the shared internal-wake lifecycle.

Kept apart from ``subtree_cancellation``: ``job_store`` imports that module at load time to enqueue stops, and
``internal_wake_jobs`` imports ``job_store``, so the runner that needs ``internal_wake_jobs`` lives here.
"""

from __future__ import annotations

from typing import Any

from agentflow_core.batch import internal_wake_jobs, subtree_cancellation


async def process_subtree_cancellation_job(
    *, job_id: str, request_payload: dict[str, Any], tenant_id: str, user_id: str
) -> None:
    work = subtree_cancellation.subtree_cancellation_work(
        job_id=job_id, request_payload=request_payload, tenant_id=tenant_id, user_id=user_id
    )
    await internal_wake_jobs.run_internal_wake_job(
        job_id=job_id, tenant_id=tenant_id, user_id=user_id, role="Subtree cancellation", work=work
    )


__all__ = ["process_subtree_cancellation_job"]
