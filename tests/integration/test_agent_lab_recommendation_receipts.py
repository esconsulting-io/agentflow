"""Completed analyst proposals and their evidence survive replacement of the current UI state."""

import hashlib
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.endpoints import agent_lab
from agentflow_core.batch.job_store import get_status
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.models.agent_lab_recommendations import (
    AgentLabAutoState,
    AgentLabEvidenceSnapshot,
    AgentLabRecommendationAttempt,
    AgentLabRecommendationProvenance,
    AgentLabRecommendationResult,
)
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.workers import agent_lab_recommendation_jobs as jobs, agent_lab_recommendations as recommendations
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_worker_retains_proposals_and_exact_evidence_after_new_recommendations_replace_ui_state(
    processing_tenant, monkeypatch
):
    owner = authenticated_principal_fixture(user_id="receipt-owner", tenant_name=processing_tenant)
    set_full_context_fixture(None, processing_tenant, owner.user_id, auth_principal=owner)
    attempt_id = "labrec_" + uuid.uuid4().hex
    job_id = jobs.recommendation_job_id(attempt_id)
    auto = AgentLabAutoState(
        mode="auto", attempt=AgentLabRecommendationAttempt(id=attempt_id, job_id=job_id, status="queued")
    )
    parent = await ConversationService.create_conversation(
        owner_user_id=owner.user_id,
        origin_type="agent_lab",
        metadata={"agent_lab": {"candidates": [], "auto": auto.model_dump(exclude_none=True)}},
    )
    snapshot = AgentLabEvidenceSnapshot(
        session_id=parent.id,
        source_conversation_id=parent.id,
        source_agent_id="source-agent",
        source_agent_name="Source",
        source_user_part_id="source-user",
        source_assistant_part_id="source-answer",
        current_agent_config={},
        source_trace={},
        user_feedback={},
        messages=[],
        available_options={},
    )
    evidence = snapshot.model_dump_json()
    evidence_id = "labrec_evidence_" + uuid.uuid4().hex
    await SystemEventStore.add_system_event_part(
        conversation_id=parent.id,
        part_id=evidence_id,
        content=evidence,
        extra_metadata={"agent_lab_event": "recommendation_evidence", "ui_hidden": True},
    )
    provenance = AgentLabRecommendationProvenance(
        model_id="openai/gpt-5.4",
        response_model="provider-version",
        reasoning=ReasoningConfig(),
        prompt_name="agent_lab_analyst",
        prompt_version="agent-lab-analyst/v1",
        prompt_sha256="a" * 64,
        evidence_sha256=hashlib.sha256(evidence.encode()).hexdigest(),
        evidence_bytes=len(evidence.encode()),
        created_at=utc_now_aware().isoformat(),
    )
    result = AgentLabRecommendationResult.model_validate(
        {
            "provenance": provenance,
            "proposals": [
                {
                    "id": "smaller-answer",
                    "title": "Shorter answer",
                    "hypothesis": "The answer was unnecessarily long.",
                    "changes": [
                        {
                            "path": "max_tokens",
                            "operation": "set",
                            "value": 512,
                            "rationale": "Bound completion length.",
                        }
                    ],
                    "effective_config": {"runtime_overrides": {"max_tokens": 512}},
                    "expected_tradeoffs": "Less room for an extended answer.",
                }
            ],
        }
    )

    async def analyst(_snapshot, *, tenant_id, analyst_model_id=None):
        assert tenant_id == processing_tenant and analyst_model_id == "openai/gpt-5.4"
        return result

    monkeypatch.setattr(jobs, "recommend_agent_lab_configurations", analyst)
    funding = tenant_budget_context(processing_tenant)
    await jobs.enqueue_agent_lab_recommendation(
        session_id=parent.id,
        attempt_id=attempt_id,
        evidence_part_id=evidence_id,
        user_id=owner.user_id,
        budget_context=funding,
        model_policy_overlay=None,
        analyst_model_id="openai/gpt-5.4",
    )
    await jobs.process_agent_lab_recommendation_job(
        job_id=job_id,
        tenant_id=processing_tenant,
        budget_context=funding.model_dump(mode="json", by_alias=True),
        request_payload={
            "session_id": parent.id,
            "attempt_id": attempt_id,
            "evidence_part_id": evidence_id,
            "model_policy_overlay": None,
            "analyst_model_id": "openai/gpt-5.4",
            "requested_by_user_id": owner.user_id,
        },
    )
    assert (await get_status(job_id))["status"] == "completed"
    updated = await ConversationService.get_conversation(parent.id)
    completed = recommendations.agent_lab_auto_state(updated)
    assert completed.proposals[0].provenance.evidence_part_id == evidence_id
    await recommendations.update_agent_lab_auto_state(
        updated, AgentLabAutoState(mode="manual"), expected_auto=completed
    )
    retained = await ConversationService.get_conversation_part(evidence_id, conversation_id=parent.id)
    assert retained.content == evidence and retained.replaced_at is None
    app = FastAPI()
    app.include_router(agent_lab.router, prefix="/api/v1")
    app.dependency_overrides[agent_lab.get_current_principal] = lambda: owner
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/v1/agent-lab/sessions/{parent.id}/recommendation-receipts")
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["next_before_seq"] is None
        (saved,) = payload["receipts"]
        assert saved["attempt_id"] == attempt_id and saved["job_id"] == job_id
        assert saved["result"]["proposals"][0]["id"] == "smaller-answer"
        assert saved["result"]["provenance"]["evidence_sha256"] == provenance.evidence_sha256
        assert saved["result"]["provenance"]["evidence_part_id"] == evidence_id
        assert saved["result"]["provenance"]["requested_by_user_id"] == owner.user_id
        outsider = authenticated_principal_fixture(user_id="receipt-outsider", tenant_name=processing_tenant)
        app.dependency_overrides[agent_lab.get_current_principal] = lambda: outsider
        denied = await client.get(f"/api/v1/agent-lab/sessions/{parent.id}/recommendation-receipts")
        assert denied.status_code == 404
