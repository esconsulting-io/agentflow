"""Promotion evidence is captured once and addressed by the created agent's server origin."""

import hashlib
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from framework.models.evaluation_lab import AgentLabPromotionEvidence
from framework.services.conversation_service import ConversationService

PROMOTION_EVIDENCE_EVENT = "promotion_evidence"


async def retain_promotion_evidence(evidence: AgentLabPromotionEvidence) -> dict[str, Any]:
    content = evidence.model_dump_json()
    part_id = f"lab_promotion_{uuid4().hex}"
    await ConversationService.add_system_event_part(
        conversation_id=evidence.session_id,
        part_id=part_id,
        content=content,
        extra_metadata={"agent_lab_event": PROMOTION_EVIDENCE_EVENT, "ui_hidden": True},
    )
    return {
        "session_id": evidence.session_id,
        "candidate_id": evidence.candidate_id,
        "message_id": evidence.message_id,
        "source_agent_id": evidence.source_agent_id,
        "promotion_receipt_id": part_id,
        "promotion_receipt_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "validation_run_id": evidence.validated.run_id,
        "validation_candidate_position": evidence.validated.candidate_position,
        "validation_question_count": len(evidence.validated.questions),
        **(
            {"validation_trials_per_question": evidence.trials_per_question} if evidence.trials_per_question > 1 else {}
        ),
    }


async def load_promotion_evidence(session_id: str, origin: dict[str, Any]) -> AgentLabPromotionEvidence:
    if origin.get("session_id") != session_id or not isinstance(origin.get("promotion_receipt_id"), str):
        raise ValueError("This agent has no retained promotion evidence")
    part = await ConversationService.get_conversation_part(origin["promotion_receipt_id"], conversation_id=session_id)
    if (
        part is None
        or part.replaced_at is not None
        or part.part_type != "system_event"
        or part.extra_metadata.get("agent_lab_event") != PROMOTION_EVIDENCE_EVENT
        or not isinstance(part.content, str)
        or hashlib.sha256(part.content.encode()).hexdigest() != origin.get("promotion_receipt_sha256")
    ):
        raise ValueError("The retained promotion evidence is unavailable or changed")
    try:
        evidence = AgentLabPromotionEvidence.model_validate_json(part.content)
    except ValidationError as exc:
        raise ValueError("The retained promotion evidence is incomplete or invalid") from exc
    if (
        evidence.session_id != session_id
        or evidence.candidate_id != origin.get("candidate_id")
        or evidence.message_id != origin.get("message_id")
        or evidence.source_agent_id != origin.get("source_agent_id")
        or evidence.validated.run_id != origin.get("validation_run_id")
        or evidence.validated.candidate_position != origin.get("validation_candidate_position")
    ):
        raise ValueError("The retained promotion evidence belongs to a different selection")
    return evidence
