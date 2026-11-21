"""Background prompt guardrail settlement as conversation review reads it, over the session PostgreSQL tenant.

A positive background prompt verdict is stored twice on the run: the verdict audit in
``guardrails.evaluations["prompt:background"]`` and the settlement record in ``guardrails.evaluation``. The review on
the user message must report how the block settled, not the verdict that started it. Only the guardrail model call is
stubbed; the settlement writes, the run metadata and ``GET /conversations/{id}/messages`` are real.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
import os
import time
from typing import Any
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.endpoints import conversations as conversation_endpoints
from app.endpoints.chat_preparation import _reserve_seq_and_persist_user_message
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.guardrails import prompt_guardrails
from framework.guardrails.catalog import assign_agent_guardrail
from framework.guardrails.constants import PII_GUARDRAIL_ID, GuardrailEvaluationStatus
from framework.guardrails.execution import (
    GuardrailEvaluation,
    record_guardrail_run_evaluation,
    resolve_guardrail_execution_plan,
)
from framework.guardrails.prompt_guardrails import GuardrailModelResponse, PromptGuardrailJob
from framework.guardrails.review import build_guardrail_evaluation_record
from framework.services.conversation_service import ConversationService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
]

_OWNER = canonical_test_user_id("prompt-guardrail-review-owner")
_VERDICT = {
    "state": 1,
    "label": "PII",
    "evidence": "A personal phone number.",
    "triggered_guardrail_ids": [PII_GUARDRAIL_ID],
}


async def _block_verdict(**_kwargs: Any) -> GuardrailModelResponse:
    return GuardrailModelResponse(content=json.dumps(_VERDICT), finish_reason="stop")


async def _user_message(conversation_id: str, content: str) -> tuple[str, int]:
    message_id = f"msg_{uuid.uuid4().hex[:12]}"
    await _reserve_seq_and_persist_user_message(
        conversation_id=conversation_id,
        message_id=message_id,
        content=content,
        log_label="prompt guardrail review test",
    )
    part = await ConversationService.get_conversation_part(message_id)
    assert part is not None
    return message_id, part.seq


async def _user_message_reviews(tenant: str, conversation_id: str) -> dict[str, dict[str, Any] | None]:
    app = FastAPI()
    app.include_router(conversation_endpoints.router, prefix="/api/v1")
    principal = authenticated_principal_fixture(user_id=_OWNER, tenant_name=tenant)
    app.dependency_overrides[conversation_endpoints.get_current_principal] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(f"/api/v1/conversations/{conversation_id}/messages")
    assert response.status_code == 200, response.text
    return {
        message["id"]: message["guardrails"] for message in response.json()["messages"] if message["role"] == "user"
    }


@pytest.fixture
async def tenant() -> AsyncIterator[str]:
    name = os.environ["TENANT"]
    set_current_tenant(name)
    await close_database()
    try:
        yield name
    finally:
        await close_database()
        set_current_tenant(None)


@pytest.mark.asyncio
async def test_review_reports_how_a_background_prompt_block_settled(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prompt_guardrails, "_call_guardrail_model", _block_verdict)
    db = await get_database()
    agent = await db.upsert_agent({"name": f"Prompt Guardrail Review {uuid.uuid4().hex}"})
    await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="prompt-review-test")
    catalog = await db.get_db_guardrail(PII_GUARDRAIL_ID)
    plan = await resolve_guardrail_execution_plan(agent.id)
    assert [guardrail.slug for guardrail in plan.prompt_background] == [PII_GUARDRAIL_ID]
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, agent_id=agent.id)

    async def settle(message_id: str, seq: int) -> str:
        root_call_id = f"call_{uuid.uuid4().hex[:12]}"
        run = await ConversationService.create_run(
            conversation_id=conversation.id,
            message_id=message_id,
            root_call_id=root_call_id,
            user_id=_OWNER,
            status="completed",
        )
        await prompt_guardrails._run_prompt_guardrails(
            PromptGuardrailJob(
                tenant=tenant,
                user_id=_OWNER,
                agent_id=agent.id,
                conversation_id=conversation.id,
                message_id=message_id,
                root_call_id=root_call_id,
                run_id=run.id,
                user_text="Call me on 555-0100.",
                target_user_seq=seq,
                target_assistant_seq=seq + 1,
            ),
            execution_plan=plan,
        )
        return run.id

    # A newer user message arrives before the verdict, so the block is superseded and never applied.
    superseded_id, superseded_seq = await _user_message(conversation.id, "Call me on 555-0100.")
    await _user_message(conversation.id, "Never mind, what is the weather?")
    superseded_run = await ConversationService.get_run(await settle(superseded_id, superseded_seq))
    assert superseded_run is not None
    stored = superseded_run.metadata["guardrails"]
    assert stored["evaluations"]["prompt:background"]["status"] == GuardrailEvaluationStatus.BLOCKED
    assert stored["evaluation"]["status"] == GuardrailEvaluationStatus.SUPERSEDED

    # The block on the latest user message is applied.
    blocked_id, blocked_seq = await _user_message(conversation.id, "Call me on 555-0100.")
    blocked_run = await ConversationService.get_run(await settle(blocked_id, blocked_seq))
    assert blocked_run is not None
    assert blocked_run.metadata["guardrails"]["evaluation"]["status"] == GuardrailEvaluationStatus.BLOCKED

    # A block the replacement could not be applied for settles straight from block_pending, as stored by the
    # settlement writers when the apply step raises.
    not_applied_id, _ = await _user_message(conversation.id, "Call me on 555-0100.")
    not_applied_run = await ConversationService.create_run(
        conversation_id=conversation.id, message_id=not_applied_id, user_id=_OWNER, status="completed"
    )
    await record_guardrail_run_evaluation(
        not_applied_run.id,
        plan.prompt_background,
        stage="prompt",
        execution_mode="background",
        started_at=time.perf_counter(),
        evaluation=GuardrailEvaluation(
            passed=False,
            state=_VERDICT["state"],
            label=_VERDICT["label"],
            evidence=_VERDICT["evidence"],
            triggered_guardrail_ids=(PII_GUARDRAIL_ID,),
            feedback=(_VERDICT["evidence"],),
            replacement_message=catalog["replacement_message"],
        ),
    )
    verdict = prompt_guardrails.parse_guardrail_verdict(json.dumps(_VERDICT), (PII_GUARDRAIL_ID,))
    await prompt_guardrails._initialize_prompt_guardrail_block_metadata(
        not_applied_run.id,
        build_guardrail_evaluation_record(
            status=GuardrailEvaluationStatus.BLOCK_PENDING,
            guardrail_ids=(PII_GUARDRAIL_ID,),
            latency_ms=5,
            verdict=verdict,
        ),
    )
    await prompt_guardrails._finalize_prompt_guardrail_block_metadata(
        not_applied_run.id,
        outcome=GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED,
        payload=build_guardrail_evaluation_record(
            status=GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED,
            guardrail_ids=(PII_GUARDRAIL_ID,),
            latency_ms=5,
            verdict=verdict,
            error_type="RuntimeError",
            error_message="replacement failed",
        ),
    )

    reviews = await _user_message_reviews(tenant, conversation.id)

    expected = {
        superseded_id: GuardrailEvaluationStatus.SUPERSEDED,
        blocked_id: GuardrailEvaluationStatus.BLOCKED,
        not_applied_id: GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED,
    }
    for message_id, status in expected.items():
        review = reviews[message_id]
        assert review is not None, message_id
        assert (review["status"], review["stage"], review["execution_mode"]) == (status, "prompt", "background")
        assert (review["state"], review["label"], review["triggered_guardrail_ids"]) == (
            1,
            "PII",
            [PII_GUARDRAIL_ID],
        )
    assert reviews[not_applied_id]["error_type"] == "RuntimeError"
