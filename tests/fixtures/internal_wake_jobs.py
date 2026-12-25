"""Infrastructure seam for hidden-turn orchestration tests; PG/Redis tests use the real lifecycle."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from agentflow_core.batch import internal_wake_jobs
from agentflow_core.batch.job_store import RetryProcessingOutcome


@pytest.fixture
def internal_wake_backend(monkeypatch):
    async def renew_lease(awaitable, _ownership, *, interval_seconds):
        return await awaitable

    for name in ("save_results", "mark_completed", "mark_failed", "defer_processing_job"):
        monkeypatch.setattr(internal_wake_jobs, name, AsyncMock(return_value=True))
    monkeypatch.setattr(internal_wake_jobs, "register_call", AsyncMock(return_value=asyncio.Event()))
    monkeypatch.setattr(internal_wake_jobs, "deregister_call", AsyncMock())
    monkeypatch.setattr(internal_wake_jobs, "run_with_processing_lease", renew_lease)
    monkeypatch.setattr(
        internal_wake_jobs, "retry_processing_job", AsyncMock(return_value=RetryProcessingOutcome.EXHAUSTED)
    )
