"""Regression coverage for recommendation queue terminal states."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from framework.services import agent_lab_recommendation_jobs as jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
async def test_stale_attempt_can_retry_when_batch_job_is_terminal(monkeypatch, status):
    monkeypatch.setattr(jobs, "fail_unfinished_job_if_stale", AsyncMock(return_value=False))
    monkeypatch.setattr(jobs, "get_status", AsyncMock(return_value={"status": status}))

    assert await jobs.expire_agent_lab_recommendation_if_stale("job-1") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["queued", "processing"])
async def test_active_batch_job_blocks_retry(monkeypatch, status):
    monkeypatch.setattr(jobs, "fail_unfinished_job_if_stale", AsyncMock(return_value=False))
    monkeypatch.setattr(jobs, "get_status", AsyncMock(return_value={"status": status}))

    assert await jobs.expire_agent_lab_recommendation_if_stale("job-1") is False


@pytest.mark.asyncio
async def test_malformed_recommendation_job_fails_without_leaving_attempt_queued(monkeypatch):
    ownership = SimpleNamespace(job_id="job-1")
    mark_failed = AsyncMock()
    fail_attempt = AsyncMock()
    remove_evidence = AsyncMock()
    monkeypatch.setattr(jobs, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(jobs, "mark_failed", mark_failed)
    monkeypatch.setattr(jobs, "_fail_attempt", fail_attempt)
    monkeypatch.setattr(jobs, "remove_agent_lab_recommendation_evidence", remove_evidence)

    await jobs.process_agent_lab_recommendation_job(
        job_id="job-1",
        request_payload={
            "session_id": "lab-session",
            "attempt_id": "attempt-1",
        },
        tenant_id="tenant-1",
    )

    fail_attempt.assert_awaited_once_with(
        "lab-session",
        "attempt-1",
        "Recommendation job metadata is invalid",
    )
    mark_failed.assert_awaited_once_with(ownership, "Recommendation job metadata is invalid")
    remove_evidence.assert_not_awaited()


@pytest.mark.asyncio
async def test_recommendation_failure_publishes_safe_provider_error(monkeypatch):
    ownership = SimpleNamespace(job_id="job-1")
    fail_attempt = AsyncMock()
    mark_failed = AsyncMock()
    monkeypatch.setattr(jobs, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(
        jobs.ConversationService,
        "get_conversation",
        AsyncMock(side_effect=RuntimeError("provider credentials unavailable")),
    )
    monkeypatch.setattr(jobs, "_fail_attempt", fail_attempt)
    monkeypatch.setattr(jobs, "mark_failed", mark_failed)
    monkeypatch.setattr(jobs, "remove_agent_lab_recommendation_evidence", AsyncMock())

    await jobs.process_agent_lab_recommendation_job(
        job_id="job-1",
        request_payload={
            "session_id": "lab-session",
            "attempt_id": "attempt-1",
            "evidence_part_id": "evidence-1",
        },
        tenant_id="tenant-1",
    )

    fail_attempt.assert_awaited_once_with(
        "lab-session",
        "attempt-1",
        "provider credentials unavailable",
    )
    mark_failed.assert_awaited_once_with(ownership, "provider credentials unavailable")


@pytest.mark.asyncio
async def test_legacy_recommendation_job_completes_without_writing_session_state(monkeypatch):
    ownership = SimpleNamespace(job_id="job-1")
    mark_completed = AsyncMock()
    remove_evidence = AsyncMock()
    update_auto = AsyncMock()
    monkeypatch.setattr(jobs, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(jobs, "mark_completed", mark_completed)
    monkeypatch.setattr(jobs, "remove_agent_lab_recommendation_evidence", remove_evidence)
    monkeypatch.setattr(jobs, "agent_lab_auto_state", Mock(side_effect=AssertionError("legacy state was read")))
    monkeypatch.setattr(jobs, "update_agent_lab_auto_state", update_auto)
    monkeypatch.setattr(
        jobs.ConversationService,
        "get_conversation",
        AsyncMock(
            return_value=SimpleNamespace(
                metadata={"agent_lab": {"record_type": "session", "targets": [], "lanes": []}},
            )
        ),
    )

    await jobs.process_agent_lab_recommendation_job(
        job_id="job-1",
        request_payload={
            "session_id": "lab-session",
            "attempt_id": "attempt-1",
            "evidence_part_id": "evidence-1",
        },
        tenant_id="tenant-1",
    )

    mark_completed.assert_awaited_once_with(ownership)
    remove_evidence.assert_awaited_once_with("lab-session", "evidence-1", "job-1")
    update_auto.assert_not_awaited()


@pytest.mark.asyncio
async def test_recommendation_job_failure_marks_batch_job_failed_when_attempt_publish_fails(monkeypatch):
    ownership = SimpleNamespace(job_id="job-1")
    monkeypatch.setattr(jobs, "_fail_attempt", AsyncMock(side_effect=RuntimeError("state store unavailable")))
    mark_failed = AsyncMock()
    monkeypatch.setattr(jobs, "mark_failed", mark_failed)

    await jobs._finalize_failed_recommendation(
        ownership,
        "lab-session",
        "attempt-1",
        "Recommendation generation timed out",
        "Recommendation generation timed out",
    )

    mark_failed.assert_awaited_once_with(ownership, "Recommendation generation timed out")
