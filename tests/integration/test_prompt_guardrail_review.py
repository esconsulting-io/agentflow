"""Background prompt guardrail settlement as conversation review reads it, over the session PostgreSQL tenant.

A positive background prompt verdict is one record, ``guardrails.evaluations["prompt:background"]``, written
``block_pending`` and settled in place. The review on the user message must report how the block settled, not the
verdict that started it. Only the guardrail model call is stubbed; the settlement writes, stale recovery, the run
metadata and ``GET /conversations/{id}/messages`` are real.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
import json
import os
import time
from typing import Any
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.endpoints import conversations as conversation_endpoints
from app.endpoints.chat_message_persistence import reserve_seq_and_persist_user_message
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.conversation_management.conversation_service import ConversationService
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.guardrails import llm_evaluator, prompt_block
from framework.guardrails.catalog import assign_agent_guardrail
from framework.guardrails.catalog_store import GuardrailCatalogStore
from framework.guardrails.constants import PII_GUARDRAIL_ID, GuardrailEvaluationStatus
from framework.guardrails.execution import (
    GuardrailEvaluation,
    record_guardrail_run_evaluation,
    resolve_guardrail_execution_plan,
)
from framework.guardrails.llm_evaluator import GuardrailModelResponse
from framework.guardrails.prompt_block import PromptGuardrailJob
from framework.guardrails.settlement import (
    PROMPT_BACKGROUND_EVALUATION_KEY,
    STALE_SETTLEMENT_AFTER,
    claim_block_application,
    finalize_unapplied_block,
    recover_stale_settlements,
    renew_block_application,
)
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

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
    await reserve_seq_and_persist_user_message(
        conversation_id=conversation_id,
        message_id=message_id,
        content=content,
        log_label="prompt guardrail review test",
    )
    part = await ConversationService.get_conversation_part(message_id)
    assert part is not None
    return message_id, part.seq


async def _user_message_reviews(review_tenant: str, conversation_id: str) -> dict[str, dict[str, Any] | None]:
    app = FastAPI()
    app.include_router(conversation_endpoints.router, prefix="/api/v1")
    principal = authenticated_principal_fixture(user_id=_OWNER, tenant_name=review_tenant)
    app.dependency_overrides[conversation_endpoints.get_current_principal] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(f"/api/v1/conversations/{conversation_id}/messages")
    assert response.status_code == 200, response.text
    return {
        message["id"]: message["guardrails"] for message in response.json()["messages"] if message["role"] == "user"
    }


@pytest.fixture
async def review_tenant() -> AsyncIterator[str]:
    name = os.environ["TENANT"]
    set_current_tenant(name)
    await close_database()
    try:
        yield name
    finally:
        await close_database()
        set_current_tenant(None)


async def test_review_reports_how_a_background_prompt_block_settled(
    review_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(llm_evaluator, "call_guardrail_model", _block_verdict)
    db = await get_database()
    agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Prompt Guardrail Review {uuid.uuid4().hex}"})
    await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="prompt-review-test")
    catalog = await GuardrailCatalogStore(db).get_db_guardrail(PII_GUARDRAIL_ID)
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
        await prompt_block._run_prompt_guardrails(
            PromptGuardrailJob(
                tenant=review_tenant,
                user_id=_OWNER,
                agent_id=agent.id,
                conversation_id=conversation.id,
                message_id=message_id,
                root_call_id=root_call_id,
                run_id=run.id,
                user_text="Call me on 555-0100.",
                target_user_seq=seq,
                target_assistant_seq=seq + 1,
                dialogue=(),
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
    assert set(stored) == {"evaluations"}
    assert stored["evaluations"][PROMPT_BACKGROUND_EVALUATION_KEY]["status"] == GuardrailEvaluationStatus.SUPERSEDED

    # The block on the latest user message is applied.
    blocked_id, blocked_seq = await _user_message(conversation.id, "Call me on 555-0100.")
    blocked_run = await ConversationService.get_run(await settle(blocked_id, blocked_seq))
    assert blocked_run is not None
    blocked_record = blocked_run.metadata["guardrails"]["evaluations"][PROMPT_BACKGROUND_EVALUATION_KEY]
    assert blocked_record["status"] == GuardrailEvaluationStatus.BLOCKED
    assert blocked_record["apply_started_at"] <= blocked_record["apply_heartbeat_at"]

    # A claimed block whose replacement raised settles blocked_not_applied with the error; recovery then leaves it.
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
        status=GuardrailEvaluationStatus.BLOCK_PENDING,
    )
    assert await claim_block_application(not_applied_run.id) is True
    assert await claim_block_application(not_applied_run.id) is False
    await finalize_unapplied_block(
        not_applied_run.id,
        outcome=GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED,
        error_type="RuntimeError",
        error_message="replacement failed",
    )

    reviews = await _user_message_reviews(review_tenant, conversation.id)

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


def _pending_record(status: GuardrailEvaluationStatus, activity_at: str) -> dict[str, Any]:
    record: dict[str, Any] = {
        "status": status,
        "stage": "prompt",
        "execution_mode": "background",
        "guardrail_ids": [PII_GUARDRAIL_ID],
        "latency_ms": 5,
        "evaluated_at": activity_at,
        "state": 1,
        "label": "PII",
        "triggered_guardrail_ids": [PII_GUARDRAIL_ID],
    }
    if status == GuardrailEvaluationStatus.BLOCK_APPLYING:
        record["apply_started_at"] = activity_at
        record["apply_heartbeat_at"] = activity_at
    return {"guardrails": {"evaluations": {PROMPT_BACKGROUND_EVALUATION_KEY: record}}}


async def test_recovery_cannot_settle_a_claim_renewed_since_its_snapshot(review_tenant: str) -> None:
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER)
    stale_at = (utc_now_naive() - STALE_SETTLEMENT_AFTER - timedelta(minutes=1)).isoformat()
    snapshot = await ConversationService.create_run(
        conversation_id=conversation.id,
        user_id=_OWNER,
        status="completed",
        metadata=_pending_record(GuardrailEvaluationStatus.BLOCK_APPLYING, stale_at),
    )
    assert await renew_block_application(snapshot.id) is True
    renewed = await ConversationService.get_run(snapshot.id)
    assert renewed is not None
    assert await recover_stale_settlements([snapshot]) is False
    stored = await ConversationService.get_run(snapshot.id)
    assert stored is not None
    assert stored.metadata == renewed.metadata
    assert stored.metadata["guardrails"]["evaluations"][PROMPT_BACKGROUND_EVALUATION_KEY]["status"] == (
        GuardrailEvaluationStatus.BLOCK_APPLYING
    )


async def test_stale_settlements_recover_and_live_ones_keep_the_conversation_active(review_tenant: str) -> None:
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER)
    stale_at = (utc_now_naive() - STALE_SETTLEMENT_AFTER - timedelta(minutes=1)).isoformat()
    fresh_at = utc_now_naive().isoformat()
    runs = {}
    for name, status, activity_at in (
        ("stale_pending", GuardrailEvaluationStatus.BLOCK_PENDING, stale_at),
        ("stale_applying", GuardrailEvaluationStatus.BLOCK_APPLYING, stale_at),
        ("live_applying", GuardrailEvaluationStatus.BLOCK_APPLYING, fresh_at),
    ):
        message_id, _ = await _user_message(conversation.id, name)
        runs[name] = await ConversationService.create_run(
            conversation_id=conversation.id,
            message_id=message_id,
            root_call_id=f"call_{uuid.uuid4().hex[:12]}",
            user_id=_OWNER,
            status="completed",
            metadata=_pending_record(status, activity_at),
        )

    assert await recover_stale_settlements(runs.values()) is True
    stored = {name: await ConversationService.get_run(run.id) for name, run in runs.items()}
    records = {
        name: run.metadata["guardrails"]["evaluations"][PROMPT_BACKGROUND_EVALUATION_KEY]
        for name, run in stored.items()
        if run is not None
    }
    for name in ("stale_pending", "stale_applying"):
        assert records[name]["status"] == GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED
        assert records[name]["error_type"] == "GuardrailSettlementInterrupted"
    assert records["live_applying"]["status"] == GuardrailEvaluationStatus.BLOCK_APPLYING

    # The records already read are settled now, so recovering them again changes nothing.
    assert await recover_stale_settlements(runs.values()) is False

    unclaimed = await ConversationService.create_run(
        conversation_id=conversation.id,
        user_id=_OWNER,
        status="completed",
        metadata=_pending_record(GuardrailEvaluationStatus.BLOCK_PENDING, fresh_at),
    )
    with pytest.raises(ValueError, match="Applied guardrails must commit with their answer replacement"):
        await finalize_unapplied_block(
            unclaimed.id, outcome=GuardrailEvaluationStatus.BLOCKED, error_type=None, error_message=None
        )
    unclaimed_run = await ConversationService.get_run(unclaimed.id)
    assert unclaimed_run is not None
    assert (
        unclaimed_run.metadata["guardrails"]["evaluations"][PROMPT_BACKGROUND_EVALUATION_KEY]["status"]
        == GuardrailEvaluationStatus.BLOCK_PENDING
    )
