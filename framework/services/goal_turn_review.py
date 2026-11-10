"""Advisory review of completed goal turns."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from config.settings import (
    GOAL_JUDGE_MODE,
    GOAL_JUDGE_SAMPLE_RATE,
)
from framework.citations.egress import expand_visible_citation_parts
from framework.context.tool_context import get_tenant_id
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    ConversationPartData,
    is_user_visible_part,
)
from framework.goals.models import (
    GOAL_ACTIVE_STATUSES,
    GoalEventData,
    GoalSnapshot,
    GoalTurnReviewEvidenceSourceType,
    GoalTurnReviewFinding,
)
from framework.goals.prompt_json import json_for_goal_prompt
from framework.llm.litellm_service import LiteLLMService
from framework.llm.model_registry import background_reasoning_for_model
from framework.llm.response_formats import strict_json_schema
from framework.llm.service_tier import get_background_service_tier
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.observability.usage_context import LLMUsageContext
from framework.security.redaction import redact_value
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import is_execution_response_part_type
from framework.services.goal_service import GoalService
from framework.services.service_registry import ServiceRegistry

logger = get_logger()

GOAL_JUDGE_MAX_TOKENS = 1400

_ID_MAX_CHARS = 255
_MESSAGE_MAX_CHARS = 6000
_MAX_TURN_MESSAGES = 20
_SOURCE_EVENT_HASH_PREFIX = "sha256:"
_VERSION_BUMP_EVENTS_ALLOWED_FOR_REVIEW = frozenset({"criteria_updated", "details_updated", "journal_updated"})


@dataclass(frozen=True, slots=True)
class GoalTurnReviewMessage:
    id: str
    role: Literal["user", "assistant"]
    content: str

    def to_prompt_payload(self) -> dict[str, str]:
        return {"id": self.id, "role": self.role, "content": self.content}


@dataclass(frozen=True, slots=True)
class GoalTurnReviewEvidenceSource:
    source_type: GoalTurnReviewEvidenceSourceType
    id: str
    summary: str
    content: str | None = None

    def to_prompt_payload(self) -> dict[str, str]:
        payload = {
            "source_type": self.source_type,
            "source_id": self.id,
            "summary": self.summary,
        }
        if self.content:
            payload["content"] = self.content
        return payload


class GoalTurnReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    drift_detected: bool
    summary: str = Field(max_length=1000)
    findings: list[GoalTurnReviewFinding] = Field(max_length=5)

    @model_validator(mode="after")
    def _validate_decision(self) -> GoalTurnReviewDecision:
        if self.summary != self.summary.strip():
            raise ValueError("summary cannot include leading or trailing whitespace")
        if self.drift_detected:
            if not self.summary or not self.findings:
                raise ValueError("drift decisions require a summary and at least one finding")
        elif self.summary or self.findings:
            raise ValueError("no-drift decisions require an empty summary and findings")
        return self


_EVIDENCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source_type": {"type": "string", "enum": ["conversation_part", "tool_result", "workflow_event"]},
        "source_id": {"type": "string"},
    },
    "required": ["source_type", "source_id"],
    "additionalProperties": False,
}

_FINDING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "inconsistency": {"type": "string"},
        "recommendation": {"type": "string"},
        "evidence": {
            "type": "array",
            "items": _EVIDENCE_SCHEMA,
            "minItems": 1,
            "maxItems": 5,
        },
    },
    "required": ["inconsistency", "recommendation", "evidence"],
    "additionalProperties": False,
}


def _decision_response_format() -> dict[str, Any]:
    return strict_json_schema(
        "GoalTurnReviewDecision",
        {
            "drift_detected": {"type": "boolean"},
            "summary": {"type": "string"},
            "findings": {
                "type": "array",
                "items": _FINDING_SCHEMA,
                "maxItems": 5,
            },
        },
        ["drift_detected", "summary", "findings"],
    )


def _judge_selected(
    *,
    goal_id: str,
    root_call_id: str,
    mode: Literal["always", "sample", "off"],
    sample_rate: float,
) -> bool:
    if mode == "always":
        return True
    if mode == "off":
        return False
    digest = hashlib.sha256(f"{goal_id}:{root_call_id}".encode()).digest()
    bucket = int.from_bytes(digest[:8], "big") / (1 << 64)
    return bucket < sample_rate


async def review_goal_after_run_best_effort(
    *,
    conversation_id: str,
    root_call_id: str,
    status: str,
    goal_id: str | None = None,
    expected_goal_version: int | None = None,
    user_id: str,
    agent_id: str | None = None,
) -> None:
    """Schedule an advisory review without blocking the completed chat response."""
    try:
        if status != "completed":
            safe_increment("goal_judge.skipped", tags=["reason:run_status"])
            return
        if goal_id is None or expected_goal_version is None:
            safe_increment("goal_judge.skipped", tags=["reason:no_goal_context"])
            return
        if not _judge_selected(
            goal_id=goal_id,
            root_call_id=root_call_id,
            mode=GOAL_JUDGE_MODE,
            sample_rate=GOAL_JUDGE_SAMPLE_RATE,
        ):
            safe_increment("goal_judge.skipped", tags=[f"reason:{GOAL_JUDGE_MODE}"])
            return
        from framework.services.goal_turn_review_jobs import enqueue_goal_turn_review

        await enqueue_goal_turn_review(
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            goal_id=goal_id,
            expected_goal_version=expected_goal_version,
            user_id=user_id,
            agent_id=agent_id,
        )
        safe_increment("goal_judge.scheduled")
    except Exception:  # noqa: BLE001 - advisory review scheduling cannot fail chat cleanup.
        safe_increment("goal_judge.schedule_failed")
        logger.warning(
            "Failed to schedule goal turn review",
            event="goal_turn_review_schedule_failed",
            data={
                "conversation_id": conversation_id,
                "root_call_id": root_call_id,
                "goal_id": goal_id,
            },
            exc_info=True,
        )


async def review_goal_turn(
    *,
    conversation_id: str,
    root_call_id: str,
    goal_id: str,
    expected_goal_version: int,
    agent_id: str | None = None,
) -> None:
    """Flag drift without changing authoritative goal state."""
    if not _judge_selected(
        goal_id=goal_id,
        root_call_id=root_call_id,
        mode=GOAL_JUDGE_MODE,
        sample_rate=GOAL_JUDGE_SAMPLE_RATE,
    ):
        return

    idempotency_key = _review_idempotency_key(goal_id, root_call_id)
    if await GoalService.has_event_idempotency_key(goal_id, idempotency_key):
        return

    snapshot = await GoalService.get_goal(goal_id)
    if snapshot is None:
        return
    if snapshot.goal.conversation_id != conversation_id:
        return
    parts = await ConversationService.get_conversation_parts(
        conversation_id,
        root_call_id=root_call_id,
        limit=None,
    )
    turn_call_ids = {part.call_id for part in parts if part.call_id}

    recent_events: list[GoalEventData] | None = None
    if snapshot.goal.status not in GOAL_ACTIVE_STATUSES or snapshot.goal.version != expected_goal_version:
        recent_events = await GoalService.list_events_after_version(
            goal_id,
            after_version=expected_goal_version,
        )
        if _should_skip_stale_goal_context(
            snapshot,
            expected_goal_version,
            recent_events,
            turn_call_ids=turn_call_ids,
        ):
            return

    parts = await expand_visible_citation_parts(parts, surface="goal_turn_review")
    visible_turn = _visible_turn_messages(parts)
    if not visible_turn or not any(message.role == "assistant" for message in visible_turn):
        return
    if recent_events is None:
        recent_events = await GoalService.list_recent_events(goal_id, limit=20)
    evidence_sources = [
        *_turn_evidence_sources(parts, visible_turn),
        *_workflow_event_sources(recent_events),
    ]

    decision = await evaluate_goal_turn(snapshot, visible_turn, evidence_sources, agent_id=agent_id)
    _validate_evidence_sources(decision, evidence_sources)
    if not decision.drift_detected:
        return

    await GoalService.record_drift_flag(
        goal_id,
        expected_version=snapshot.goal.version,
        summary=decision.summary,
        findings=decision.findings,
        source_event_id=_bounded_source_event_id(root_call_id),
        idempotency_key=idempotency_key,
    )


async def review_goal_turn_best_effort(
    *,
    conversation_id: str,
    root_call_id: str,
    goal_id: str,
    expected_goal_version: int,
) -> None:
    """Run advisory review without allowing it to interrupt goal execution."""
    try:
        await review_goal_turn(
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            goal_id=goal_id,
            expected_goal_version=expected_goal_version,
        )
    except Exception:  # noqa: BLE001 - the advisory judge cannot own execution success.
        safe_increment("goal_judge.review_failed")
        logger.warning(
            "Goal turn review failed",
            event="goal_turn_review_failed",
            data={
                "conversation_id": conversation_id,
                "root_call_id": root_call_id,
                "goal_id": goal_id,
            },
            exc_info=True,
        )
        return


async def evaluate_goal_turn(
    snapshot: GoalSnapshot,
    visible_turn: Sequence[GoalTurnReviewMessage],
    evidence_sources: Sequence[GoalTurnReviewEvidenceSource],
    *,
    agent_id: str | None = None,
) -> GoalTurnReviewDecision:
    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)
    from framework.services.tenant_llm_service import resolve_task_model

    resolved = await resolve_task_model("goal turn review", require_json_schema=True)
    response = await llm_service.create_chat_completion(
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _evaluation_prompt(snapshot, visible_turn, evidence_sources)},
        ],
        model=resolved.model,
        max_tokens=GOAL_JUDGE_MAX_TOKENS,
        stream=False,
        # Pin background reasoning explicitly: this helper must never inherit a
        # chat-path reasoning default, whose change would silently move its
        # cost and latency budget.
        reasoning=background_reasoning_for_model(resolved.model),
        response_format=_decision_response_format(),
        tenant_id=get_tenant_id(),
        service_tier=get_background_service_tier(),
        context=LLMUsageContext(agent_id=agent_id, conversation_id=snapshot.goal.conversation_id),
        _resolved_model=resolved,
    )
    return GoalTurnReviewDecision.model_validate_json(_extract_response_text(response))


def _should_skip_stale_goal_context(
    snapshot: GoalSnapshot,
    expected_goal_version: int,
    recent_events: Sequence[GoalEventData],
    *,
    turn_call_ids: set[str],
) -> bool:
    if snapshot.goal.version == expected_goal_version:
        return snapshot.goal.status not in GOAL_ACTIVE_STATUSES
    if snapshot.goal.version < expected_goal_version:
        return True
    versioned_events = [
        event for event in recent_events if event.to_version is not None and event.to_version > expected_goal_version
    ]
    if not versioned_events:
        return True
    own_checkpoint_events = [
        event
        for event in versioned_events
        if event.event_type == "checkpointed" and event.actor_type == "agent" and event.actor_id in turn_call_ids
    ]
    if snapshot.goal.status not in GOAL_ACTIVE_STATUSES and not any(
        event.to_status == snapshot.goal.status for event in own_checkpoint_events
    ):
        return True
    return any(
        event.event_type not in _VERSION_BUMP_EVENTS_ALLOWED_FOR_REVIEW and event not in own_checkpoint_events
        for event in versioned_events
    )


def _visible_turn_messages(parts: Sequence[ConversationPartData]) -> list[GoalTurnReviewMessage]:
    messages: list[GoalTurnReviewMessage] = []
    for part in parts:
        if not is_user_visible_part(
            part.part_type,
            parent_call_id=part.parent_call_id,
            extra_metadata=part.extra_metadata,
        ):
            continue
        content = (part.content or "").strip()
        if not content:
            continue
        role: Literal["user", "assistant"] = "assistant" if part.part_type == AGENT_TEXT_PART_TYPE else "user"
        messages.append(
            GoalTurnReviewMessage(
                id=part.id,
                role=role,
                content=_truncate(content, _MESSAGE_MAX_CHARS),
            )
        )
    return messages[-_MAX_TURN_MESSAGES:]


def _turn_evidence_sources(
    parts: Sequence[ConversationPartData],
    visible_turn: Sequence[GoalTurnReviewMessage],
) -> list[GoalTurnReviewEvidenceSource]:
    sources = [
        GoalTurnReviewEvidenceSource(
            source_type="conversation_part",
            id=message.id,
            summary=f"{message.role} message",
        )
        for message in visible_turn
    ]
    for part in parts:
        if not is_execution_response_part_type(part.part_type):
            continue
        if part.status not in {"completed", "failed", "cancelled", "failed_partial", "cancelled_partial"}:
            continue
        tool_name = part.tool_name or "tool"
        sources.append(
            GoalTurnReviewEvidenceSource(
                source_type="tool_result",
                id=part.id,
                summary=f"{tool_name} {part.status or 'finished'}",
                content=_execution_part_content(part),
            )
        )
    return sources


def _workflow_event_sources(events: Sequence[GoalEventData]) -> list[GoalTurnReviewEvidenceSource]:
    sources: list[GoalTurnReviewEvidenceSource] = []
    for event in events:
        if event.actor_type != "workflow" and not event.event_type.startswith("continuation_"):
            continue
        summary = event.event_type.replace("_", " ")
        if event.source_event_id:
            summary = f"{summary} from {event.source_event_id}"
        sources.append(
            GoalTurnReviewEvidenceSource(
                source_type="workflow_event",
                id=event.id,
                summary=summary,
                content=_truncate(json_for_goal_prompt(event.payload), _MESSAGE_MAX_CHARS),
            )
        )
    return sources


def _execution_part_content(part: ConversationPartData) -> str | None:
    payload: Any
    if part.output_data is not None:
        payload = part.output_data
    elif part.error_info is not None:
        payload = redact_value(part.error_info)
    else:
        payload = part.content
    if payload is None:
        return None
    if isinstance(payload, str):
        return _truncate(payload, _MESSAGE_MAX_CHARS)
    return _truncate(json.dumps(payload, ensure_ascii=True, sort_keys=True, default=str), _MESSAGE_MAX_CHARS)


def _validate_evidence_sources(
    decision: GoalTurnReviewDecision,
    evidence_sources: Sequence[GoalTurnReviewEvidenceSource],
) -> None:
    valid_sources = {(source.source_type, source.id) for source in evidence_sources}
    for finding in decision.findings:
        for evidence in finding.evidence:
            source = (evidence.source_type, evidence.source_id)
            if source not in valid_sources:
                raise ValueError(f"goal turn review evidence source {source!r} is not available for this turn")


def _evaluation_prompt(
    snapshot: GoalSnapshot,
    visible_turn: Sequence[GoalTurnReviewMessage],
    evidence_sources: Sequence[GoalTurnReviewEvidenceSource],
) -> str:
    return json_for_goal_prompt(
        {
            "goal": {
                "id": snapshot.goal.id,
                "status": snapshot.goal.status,
                "version": snapshot.goal.version,
                "objective": snapshot.goal.objective,
                "current_summary": snapshot.goal.current_summary,
                "current_status_message": snapshot.goal.current_status_message,
            },
            "criteria": [
                {
                    "id": criterion.id,
                    "title": criterion.title,
                    "status": criterion.status,
                    "note": criterion.note,
                }
                for criterion in sorted(snapshot.criteria, key=lambda item: (item.ordinal, item.id))
            ],
            "visible_turn": [message.to_prompt_payload() for message in visible_turn],
            "evidence_sources": [source.to_prompt_payload() for source in evidence_sources],
        }
    )


def _extract_response_text(response: Any) -> str:
    choices = getattr(response, "choices", None)
    if not choices:
        raise ValueError("goal turn review LLM response did not include choices")
    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", None) if message is not None else None
    if not isinstance(content, str) or not content:
        raise ValueError("goal turn review LLM response did not include message content")
    return content


def _bounded_source_event_id(root_call_id: str) -> str:
    candidate = f"conversation_run:{root_call_id}"
    if len(candidate) <= _ID_MAX_CHARS:
        return candidate
    return f"conversation_run:{_SOURCE_EVENT_HASH_PREFIX}{_short_hash(candidate)}"


def _review_idempotency_key(goal_id: str, root_call_id: str) -> str:
    return f"goal_turn_review:{_short_hash(f'{goal_id}|judge_run|{root_call_id}')}"


def _short_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _truncate(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[: max_chars - 3].rstrip() + "..."


_SYSTEM_PROMPT = """\
You are AgentFlow's advisory goal judge. Review the latest visible conversation
turn against durable goal state. You may flag drift, but you never change goal
state.

Return JSON only.

Rules:
- Set drift_detected=false with summary="" and findings=[] when prose, actions, evidence, and durable state agree.
- Set drift_detected=true only when the turn contradicts durable state, claims unpersisted progress, omits a required
  wait, or relies on evidence too thin for its durable claim.
- summary is the one- or two-sentence user-facing review note: state what is inconsistent and what the agent should
  persist or reconsider.
- Each finding names the inconsistency and recommendation separately.
- Cite only ids from evidence_sources. Match source_type and source_id exactly.
- Do not invent facts, external events, tool results, hidden state, completed work, or missing writes.
- Do not treat assistant prose as durable state.
- External waiting is real only with successful wait tool or workflow-event evidence.
- Completion and satisfied criteria require evidence strong enough for the durable claim.
"""


__all__ = [
    "GoalTurnReviewDecision",
    "GoalTurnReviewEvidenceSource",
    "GoalTurnReviewMessage",
    "evaluate_goal_turn",
    "review_goal_after_run_best_effort",
    "review_goal_turn",
    "review_goal_turn_best_effort",
]
