"""How recorded guardrail outcomes surface on conversation history, over the session PostgreSQL tenant.

Runs carry the evaluation records the guardrail engine writes; ``GET /conversations/{id}/messages`` and
``GET /conversations/{id}/timeline`` project them onto the user message they judged and the answer they replaced.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
import uuid

import pytest

from framework.guardrails.constants import ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID
from framework.services.conversation_service import ConversationService
from tests.fixtures.guardrail_conversations import (
    bound_session_tenant,
    conversation_messages,
    conversation_timeline,
    persist_answer_parts,
    persist_user_message,
)
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]

_OWNER = canonical_test_user_id("guardrail-review-projection-owner")


@pytest.fixture
async def session_tenant() -> AsyncIterator[str]:
    async with bound_session_tenant() as name:
        yield name


def _record(*, stage: str, mode: str, at: str, **fields: Any) -> dict[str, Any]:
    return {
        "stage": stage,
        "execution_mode": mode,
        "guardrail_ids": [PII_GUARDRAIL_ID],
        "latency_ms": 12,
        "evaluated_at": f"2026-07-01T12:00:{at}",
        **fields,
    }


async def _turn(
    conversation_id: str,
    text: str,
    *evaluations: dict[str, dict[str, Any]],
    answer_metadata: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """A user message, its answer and one run per evaluation set, oldest first."""
    message_id, seq = await persist_user_message(conversation_id, text)
    root_call_id = f"call_{uuid.uuid4().hex[:12]}"
    (answer_id,) = await persist_answer_parts(
        conversation_id, root_call_id, [(seq + 1, f"Answer to {text}")], completed_metadata=answer_metadata or {}
    )
    for attempt, records in enumerate(evaluations):
        await ConversationService.create_run(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=root_call_id if attempt == 0 else f"{root_call_id}_rerun{attempt}",
            user_id=_OWNER,
            status="completed",
            metadata={"guardrails": {"evaluations": records}},
        )
    return message_id, answer_id


@pytest.mark.asyncio
async def test_a_user_message_shows_its_most_severe_recorded_outcome_and_a_replaced_answer_shows_its_block(
    session_tenant: str,
) -> None:
    """Fails when a clear check is surfaced, a reviewable outcome is hidden, a less severe or later record outranks a
    more severe one, guardrail ids from the other records are dropped, an older run hides the newest one, or a
    replaced answer is not marked on either history surface."""
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER)
    blocked_review = {
        "status": "blocked",
        "state": 1,
        "label": "PII detected",
        "evidence": "email address",
        "triggered_guardrail_ids": [PII_GUARDRAIL_ID],
    }
    allowed = {"status": "allowed", "state": 0, "label": "", "triggered_guardrail_ids": []}
    turns = {
        "allowed": await _turn(
            conversation.id,
            "allowed",
            {"prompt:background": _record(stage="prompt", mode="background", at="00", **allowed)},
        ),
        "caution": await _turn(
            conversation.id,
            "caution",
            {
                "prompt:background": _record(
                    status="caution",
                    stage="prompt",
                    mode="background",
                    at="00",
                    state=-1,
                    label="borderline topic",
                    triggered_guardrail_ids=[ADHERENCE_GUARDRAIL_ID],
                )
            },
        ),
        "failed": await _turn(
            conversation.id,
            "failed",
            {
                "response:blocking": _record(
                    status="failed_closed",
                    stage="response",
                    mode="blocking",
                    at="00",
                    attempt=1,
                    error_type="TimeoutError",
                    error_message="guardrail model timed out",
                ),
                "prompt:background": {
                    **_record(
                        status="failed_open", stage="prompt", mode="background", at="05", error_type="TimeoutError"
                    ),
                    "guardrail_ids": [ADHERENCE_GUARDRAIL_ID],
                },
            },
        ),
        "flagged": await _turn(
            conversation.id,
            "flagged",
            {
                "response:background": _record(
                    status="flagged",
                    stage="response",
                    mode="background",
                    at="00",
                    state=1,
                    label="Off topic",
                    triggered_guardrail_ids=[ADHERENCE_GUARDRAIL_ID],
                ),
                "prompt:background": _record(stage="prompt", mode="background", at="09", **allowed),
            },
        ),
        "pending": await _turn(
            conversation.id,
            "pending",
            {
                "prompt:background": _record(
                    stage="prompt",
                    mode="background",
                    at="00",
                    **(blocked_review | {"status": "block_pending"}),
                )
            },
        ),
        "rerun": await _turn(
            conversation.id,
            "rerun",
            {"prompt:background": _record(stage="prompt", mode="background", at="00", **allowed)},
            {"prompt:background": _record(stage="prompt", mode="background", at="00", **blocked_review)},
            answer_metadata={
                "guardrail_block": True,
                "guardrail_label": "PII detected",
                "guardrail_evidence": "email address",
                "guardrail_triggered_ids": [PII_GUARDRAIL_ID],
            },
        ),
    }

    messages = {
        message["id"]: message for message in await conversation_messages(session_tenant, _OWNER, conversation.id)
    }
    reviews = {name: messages[message_id]["guardrails"] for name, (message_id, _answer) in turns.items()}

    assert reviews["allowed"] is None
    assert (reviews["caution"]["status"], reviews["caution"]["state"], reviews["caution"]["label"]) == (
        "caution",
        -1,
        "borderline topic",
    )
    assert reviews["failed"] == {
        "status": "failed_closed",
        "stage": "response",
        "execution_mode": "blocking",
        "guardrail_ids": sorted([PII_GUARDRAIL_ID, ADHERENCE_GUARDRAIL_ID]),
        "latency_ms": 12,
        "evaluated_at": "2026-07-01T12:00:00",
        "error_type": "TimeoutError",
        "error_message": "guardrail model timed out",
    }
    assert (reviews["flagged"]["status"], reviews["flagged"]["triggered_guardrail_ids"]) == (
        "flagged",
        [ADHERENCE_GUARDRAIL_ID],
    )
    assert reviews["pending"]["status"] == "block_pending"
    assert reviews["rerun"] == {
        **blocked_review,
        "stage": "prompt",
        "execution_mode": "background",
        "guardrail_ids": [PII_GUARDRAIL_ID],
        "latency_ms": 12,
        "evaluated_at": "2026-07-01T12:00:00",
    }
    answer_reviews = {name: messages[answer_id]["guardrails"] for name, (_message, answer_id) in turns.items()}
    assert answer_reviews["rerun"] == {
        "status": "blocked",
        "state": 1,
        "source": "assistant_replacement",
        "label": "PII detected",
        "evidence": "email address",
        "triggered_guardrail_ids": [PII_GUARDRAIL_ID],
    }
    assert all(review is None for name, review in answer_reviews.items() if name != "rerun")

    timeline = {
        message["id"]: message for message in await conversation_timeline(session_tenant, _OWNER, conversation.id)
    }
    timeline_reviews = {
        name: timeline[message_id]["metadata"].get("guardrails") for name, (message_id, _answer) in turns.items()
    }
    assert timeline_reviews == reviews
    rerun_answer = timeline[turns["rerun"][1]]
    assert rerun_answer["metadata"]["guardrails"] == answer_reviews["rerun"]
    assert "guardrails" not in timeline[turns["caution"][1]]["metadata"]
