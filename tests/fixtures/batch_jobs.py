from __future__ import annotations

from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from framework.batch.job_store import BatchJobOwnership, ProviderPollOwnership


def make_batch_job_ownership(job_id: str) -> BatchJobOwnership:
    return BatchJobOwnership(
        job_id=job_id,
        token=uuid5(NAMESPACE_URL, f"agentflow-test-batch-job:{job_id}"),
        generation=1,
        owner_id="test-worker",
        lease_expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
    )


def make_provider_poll_ownership(job_id: str) -> ProviderPollOwnership:
    return ProviderPollOwnership(
        job_id=job_id,
        token=uuid5(NAMESPACE_URL, f"agentflow-test-provider-poll:{job_id}"),
        generation=1,
        owner_id="test-provider-poller",
        lease_expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
    )
