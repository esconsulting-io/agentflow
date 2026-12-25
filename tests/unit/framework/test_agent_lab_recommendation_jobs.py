"""Regression coverage for recommendation queue terminal states."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.models.agent_lab_recommendations import AgentLabAutoState, AgentLabRecommendationAttempt
from agentflow_core.workers import agent_lab_recommendation_jobs as jobs


def _queued_lab_attempt(monkeypatch, *, first_load_error: Exception | None = None) -> AsyncMock:
    """A lab session whose auto state holds queued attempt-1; returns the fake that saves its next state.

    With *first_load_error*, the first conversation load fails and later ones succeed.
    """
    conversation = SimpleNamespace(id="lab-session")
    auto = AgentLabAutoState(
        mode="auto", attempt=AgentLabRecommendationAttempt(id="attempt-1", job_id="job-1", status="queued")
    )
    loads = [first_load_error, conversation] if first_load_error else None
    get_conversation = AsyncMock(side_effect=loads) if loads else AsyncMock(return_value=conversation)
    monkeypatch.setattr(jobs.ConversationService, "get_conversation", get_conversation)
    monkeypatch.setattr(jobs, "is_agent_lab_session_conversation", lambda _: True)
    monkeypatch.setattr(jobs, "agent_lab_auto_state", lambda _: auto)
    save_state = AsyncMock()
    monkeypatch.setattr(jobs, "update_agent_lab_auto_state", save_state)
    return save_state


def _published_failure(save_state: AsyncMock) -> str | None:
    """The error the attempt was published as failed with."""
    save_state.assert_awaited_once()
    attempt = save_state.await_args.args[1].attempt
    assert attempt.id == "attempt-1" and attempt.status == "failed"
    return attempt.error


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
async def test_stale_attempt_can_retry_when_batch_job_is_terminal(monkeypatch, status):
    monkeypatch.setattr(jobs, "fail_unfinished_job_if_stale", AsyncMock(return_value=False))
    monkeypatch.setattr(jobs, "get_status", AsyncMock(return_value={"status": status}))

    assert await jobs.expire_agent_lab_recommendation_if_stale("job-1") is True


@pytest.mark.parametrize("status", ["queued", "processing"])
async def test_active_batch_job_blocks_retry(monkeypatch, status):
    monkeypatch.setattr(jobs, "fail_unfinished_job_if_stale", AsyncMock(return_value=False))
    monkeypatch.setattr(jobs, "get_status", AsyncMock(return_value={"status": status}))

    assert await jobs.expire_agent_lab_recommendation_if_stale("job-1") is False


async def test_malformed_recommendation_job_fails_without_leaving_attempt_queued(monkeypatch):
    ownership = SimpleNamespace(job_id="job-1")
    mark_failed = AsyncMock()
    save_state = _queued_lab_attempt(monkeypatch)
    remove_evidence = AsyncMock()
    monkeypatch.setattr(jobs, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(jobs, "mark_failed", mark_failed)
    monkeypatch.setattr(jobs, "remove_agent_lab_recommendation_evidence", remove_evidence)

    await jobs.process_agent_lab_recommendation_job(
        job_id="job-1",
        request_payload={
            "session_id": "lab-session",
            "attempt_id": "attempt-1",
        },
        tenant_id="tenant-1",
    )

    assert _published_failure(save_state) == "Recommendation job metadata is invalid"
    mark_failed.assert_awaited_once_with(ownership, "Recommendation job metadata is invalid")
    remove_evidence.assert_not_awaited()


async def test_recommendation_failure_publishes_safe_provider_error(monkeypatch):
    ownership = SimpleNamespace(job_id="job-1")
    mark_failed = AsyncMock()
    monkeypatch.setattr(jobs, "mark_processing", AsyncMock(return_value=ownership))
    save_state = _queued_lab_attempt(monkeypatch, first_load_error=RuntimeError("provider credentials unavailable"))
    monkeypatch.setattr(jobs, "mark_failed", mark_failed)
    monkeypatch.setattr(jobs, "remove_agent_lab_recommendation_evidence", AsyncMock())

    await jobs.process_agent_lab_recommendation_job(
        job_id="job-1",
        request_payload={
            "session_id": "lab-session",
            "attempt_id": "attempt-1",
            "evidence_part_id": "evidence-1",
            "model_policy_overlay": None,
        },
        tenant_id="tenant-1",
    )

    assert _published_failure(save_state) == "provider credentials unavailable"
    mark_failed.assert_awaited_once_with(ownership, "provider credentials unavailable")


async def test_recommendation_job_failure_marks_batch_job_failed_when_attempt_publish_fails(monkeypatch):
    ownership = SimpleNamespace(job_id="job-1")
    save_state = _queued_lab_attempt(monkeypatch)
    save_state.side_effect = RuntimeError("state store unavailable")
    mark_failed = AsyncMock()
    monkeypatch.setattr(jobs, "mark_failed", mark_failed)

    await jobs._finalize_failed_recommendation(
        ownership,
        "lab-session",
        "attempt-1",
        "Recommendation generation timed out",
        "Recommendation generation timed out",
    )

    assert _published_failure(save_state) == "Recommendation generation timed out"
    mark_failed.assert_awaited_once_with(ownership, "Recommendation generation timed out")


@pytest.mark.parametrize("with_funding", [True, False])
async def test_recommendation_worker_preserves_trusted_funding_and_refuses_unfunded_dispatch(monkeypatch, with_funding):
    from unittest.mock import Mock

    from agentflow_core.budget.providers import tenant_budget_context
    from agentflow_core.context.tool_context import get_tenant_id
    from agentflow_core.models.agent_lab_recommendations import AgentLabRecommendationResult
    from agentflow_core.plugins.budget_context import get_current_budget_context

    funding = tenant_budget_context("tenant-1")
    auto = AgentLabAutoState(
        mode="auto", attempt=AgentLabRecommendationAttempt(id="attempt-1", job_id="job-1", status="queued")
    )
    conversation = SimpleNamespace(id="lab-session")
    monkeypatch.setattr(jobs, "mark_processing", AsyncMock(return_value=SimpleNamespace(job_id="job-1")))
    monkeypatch.setattr(jobs.ConversationService, "get_conversation", AsyncMock(return_value=conversation))
    monkeypatch.setattr(
        jobs.ConversationService, "get_conversation_part", AsyncMock(return_value=SimpleNamespace(content="snapshot"))
    )
    monkeypatch.setattr(jobs, "is_agent_lab_session_conversation", lambda _: True)
    monkeypatch.setattr(jobs, "agent_lab_auto_state", lambda _: auto)
    monkeypatch.setattr(jobs.AgentLabEvidenceSnapshot, "model_validate_json", Mock(return_value=object()))
    updated = AsyncMock()
    monkeypatch.setattr(jobs, "update_agent_lab_auto_state", updated)
    failed = AsyncMock()
    monkeypatch.setattr(jobs, "mark_failed", failed)
    monkeypatch.setattr(jobs, "mark_completed", AsyncMock())
    monkeypatch.setattr(SystemEventStore, "add_system_event_part", AsyncMock())
    monkeypatch.setattr(jobs, "remove_agent_lab_recommendation_evidence", AsyncMock())

    async def lease(coro, ownership):
        return await coro

    monkeypatch.setattr(jobs, "run_with_processing_lease", lease)

    async def recommend(snapshot, *, tenant_id, analyst_model_id=None):
        assert get_current_budget_context() == funding
        assert get_tenant_id() == tenant_id == "tenant-1"
        from agentflow_core.llm.reasoning import ReasoningConfig
        from agentflow_core.models.agent_lab_recommendations import AgentLabRecommendationProvenance

        return AgentLabRecommendationResult(
            proposals=[],
            provenance=AgentLabRecommendationProvenance(
                model_id="openai/gpt-5.4",
                reasoning=ReasoningConfig(),
                prompt_name="agent_lab_analyst",
                prompt_version="v1",
                prompt_sha256="a" * 64,
                evidence_sha256="b" * 64,
                evidence_bytes=8,
                created_at="2026-11-28T12:00:00Z",
            ),
        )

    provider = AsyncMock(side_effect=recommend)
    monkeypatch.setattr(jobs, "recommend_agent_lab_configurations", provider)
    before = get_current_budget_context()
    await jobs.process_agent_lab_recommendation_job(
        job_id="job-1",
        request_payload={
            "session_id": "lab-session",
            "attempt_id": "attempt-1",
            "evidence_part_id": "evidence-1",
            "model_policy_overlay": None,
        },
        tenant_id="tenant-1",
        budget_context=funding.model_dump(mode="json", by_alias=True) if with_funding else None,
    )
    assert get_current_budget_context() == before
    if with_funding:
        provider.assert_awaited_once()
        assert updated.await_args.args[1].attempt.status == "completed"
        assert updated.await_args.args[1].attempt.provenance.evidence_part_id == "evidence-1"
        saved = SystemEventStore.add_system_event_part.await_args.kwargs
        assert saved["conversation_id"] == "lab-session" and saved["extra_metadata"]["attempt_id"] == "attempt-1"
        failed.assert_not_awaited()
    else:
        provider.assert_not_awaited()
        failed.assert_awaited_once()
        assert updated.await_args.args[1].attempt.status == "failed"


async def test_recommendation_queue_persists_the_verified_budget_snapshot(monkeypatch):
    from agentflow_core.budget.providers import tenant_budget_context

    create = AsyncMock()
    monkeypatch.setattr(jobs, "create_job", create)
    funding = tenant_budget_context("tenant-1")
    await jobs.enqueue_agent_lab_recommendation(
        session_id="lab-session",
        attempt_id="attempt-1",
        evidence_part_id="evidence-1",
        user_id="owner",
        budget_context=funding,
        model_policy_overlay=None,
    )
    assert create.await_args.args[3].budget_context == funding.model_dump(mode="json", by_alias=True)
    assert create.await_args.args[3].model_policy_overlay is None
    assert create.await_args.args[3].config["requested_by_user_id"] == "owner"
