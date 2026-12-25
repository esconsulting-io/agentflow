"""Promotion evidence is captured once and addressed by the created agent's server origin."""

from collections.abc import Mapping
import hashlib
from typing import NotRequired, TypedDict
from uuid import uuid4

from pydantic import ValidationError

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.evals.evaluation_lab import AgentLabPromotionEvidence

PROMOTION_EVIDENCE_EVENT = "promotion_evidence"


class AgentLabPromotionOrigin(TypedDict):
    """The promoted agent's origin record that addresses its retained evidence."""

    session_id: str
    candidate_id: str
    message_id: str
    source_agent_id: str
    promotion_receipt_id: str
    promotion_receipt_sha256: str
    validation_run_id: str
    validation_candidate_position: int
    validation_question_count: int
    validation_trials_per_question: NotRequired[int]


async def retain_promotion_evidence(evidence: AgentLabPromotionEvidence) -> AgentLabPromotionOrigin:
    content = evidence.model_dump_json()
    part_id = f"lab_promotion_{uuid4().hex}"
    await SystemEventStore.add_system_event_part(
        conversation_id=evidence.session_id,
        part_id=part_id,
        content=content,
        extra_metadata={"agent_lab_event": PROMOTION_EVIDENCE_EVENT, "ui_hidden": True},
    )
    origin: AgentLabPromotionOrigin = {
        "session_id": evidence.session_id,
        "candidate_id": evidence.candidate_id,
        "message_id": evidence.message_id,
        "source_agent_id": evidence.source_agent_id,
        "promotion_receipt_id": part_id,
        "promotion_receipt_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "validation_run_id": evidence.validated.run_id,
        "validation_candidate_position": evidence.validated.candidate_position,
        "validation_question_count": len(evidence.validated.questions),
    }
    if evidence.trials_per_question > 1:
        origin["validation_trials_per_question"] = evidence.trials_per_question
    return origin


async def load_promotion_evidence(session_id: str, origin: Mapping[str, object]) -> AgentLabPromotionEvidence:
    receipt_id = origin.get("promotion_receipt_id")
    if origin.get("session_id") != session_id or not isinstance(receipt_id, str):
        raise ValueError("This agent has no retained promotion evidence")
    part = await ConversationService.get_conversation_part(receipt_id, conversation_id=session_id)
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
