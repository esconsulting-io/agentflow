"""Controller-owned goal checkpointing after completed chat turns."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from config.settings import DEFAULT_GOAL_CHECKPOINT_LLM_MODEL
from framework.context.tool_context import get_tenant_id
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    ConversationPartData,
    is_user_visible_part,
)
from framework.goals.models import (
    GOAL_ACTIVE_STATUSES,
    GOAL_ATTENTION_MARKER_KIND_VALUES,
    GOAL_CRITERION_STATUS_VALUES,
    GoalAttentionMarkerKind,
    GoalCheckpoint,
    GoalCheckpointOutcome,
    GoalCriterionStatus,
    GoalCriterionUpdate,
    GoalEventData,
    GoalEvidence,
    GoalSnapshot,
)
from framework.goals.prompt_json import json_for_goal_prompt
from framework.llm.litellm_service import LiteLLMService
from framework.llm.response_formats import strict_json_schema
from framework.llm.service_tier import get_background_service_tier
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.observability.usage_context import LLMUsageContext
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import is_execution_response_part_type
from framework.services.goal_service import GoalService

logger = get_logger()

_ACTOR_ID = "goal_controller"
_CONTROLLER_NAME = "goal_checkpoint_controller"
_ID_MAX_CHARS = 255
_MESSAGE_MAX_CHARS = 6000
_MAX_TURN_MESSAGES = 20
_SOURCE_EVENT_HASH_PREFIX = "sha256:"
_GOAL_CONTROLLER_CHECKPOINT_OUTCOME_VALUES = ("continue", "ask_user", "block", "complete", "cancel")
_VERSION_BUMP_EVENTS_ALLOWED_FOR_CONTROLLER_RECHECK = frozenset(
    {"criteria_updated", "details_updated", "journal_updated"}
)

GoalControllerOutcome = Literal["none", "continue", "ask_user", "block", "complete", "cancel"]
GoalCheckpointRunOutcome = Literal[
    "checkpointed",
    "already_checkpointed",
    "missing_goal",
    "conversation_mismatch",
    "stale",
    "no_visible_turn",
    "noop",
]
GoalControllerCriterionStatus = Literal["unchanged", "pending", "in_progress", "satisfied", "failed", "skipped"]
GoalControllerEvidenceSourceType = Literal["conversation_part", "tool_result", "workflow_event"]
GoalControllerAttentionMarkerKind = Literal["none", "needs_approval", "needs_reply", "needs_review"]


@dataclass(frozen=True, slots=True)
class GoalControllerTurnMessage:
    """User-visible conversation part from the completed root run."""

    id: str
    role: Literal["user", "assistant"]
    content: str

    def to_prompt_payload(self) -> dict[str, str]:
        return {"id": self.id, "role": self.role, "content": self.content}


@dataclass(frozen=True, slots=True)
class GoalControllerEvidenceSource:
    """A concrete source the controller may cite as goal evidence."""

    source_type: GoalControllerEvidenceSourceType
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


@dataclass(frozen=True, slots=True)
class GoalCheckpointRunResult:
    """Discriminated result for a post-run controller pass."""

    outcome: GoalCheckpointRunOutcome
    snapshot: GoalSnapshot | None = None

    @property
    def checkpointed(self) -> bool:
        return self.outcome == "checkpointed"


class GoalControllerEvidenceDecision(BaseModel):
    """Evidence selected by the controller from the visible completed turn."""

    model_config = ConfigDict(extra="forbid")

    source_type: GoalControllerEvidenceSourceType
    source_id: str = Field(min_length=1, max_length=_ID_MAX_CHARS)
    summary: str = Field(min_length=1, max_length=500)


class GoalControllerCriterionDecision(BaseModel):
    """Criterion update proposed by the controller."""

    model_config = ConfigDict(extra="forbid")

    criterion_id: str = Field(min_length=1, max_length=_ID_MAX_CHARS)
    status: GoalControllerCriterionStatus
    note: str = Field(max_length=1000)
    evidence: list[GoalControllerEvidenceDecision] = Field(default_factory=list, max_length=5)


class GoalControllerDecision(BaseModel):
    """Structured controller verdict for one completed root run."""

    model_config = ConfigDict(extra="forbid")

    should_checkpoint: bool
    outcome: GoalControllerOutcome
    summary: str = Field(max_length=1000)
    status_message: str = Field(max_length=1000)
    attention_marker_kind: GoalControllerAttentionMarkerKind
    criterion_updates: list[GoalControllerCriterionDecision] = Field(default_factory=list, max_length=20)
    evidence: list[GoalControllerEvidenceDecision] = Field(default_factory=list, max_length=10)


GoalControllerEvaluator = Callable[
    [GoalSnapshot, Sequence[GoalControllerTurnMessage], Sequence[GoalControllerEvidenceSource]],
    Awaitable[GoalControllerDecision],
]


_EVIDENCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source_type": {"type": "string", "enum": ["conversation_part", "tool_result", "workflow_event"]},
        "source_id": {"type": "string", "minLength": 1, "maxLength": _ID_MAX_CHARS},
        "summary": {"type": "string", "minLength": 1, "maxLength": 500},
    },
    "required": ["source_type", "source_id", "summary"],
    "additionalProperties": False,
}


def _criterion_update_schema(criteria_ids: Sequence[str]) -> dict[str, Any]:
    criterion_id_schema: dict[str, Any] = {"type": "string", "minLength": 1, "maxLength": _ID_MAX_CHARS}
    if criteria_ids:
        criterion_id_schema["enum"] = list(criteria_ids)
    return {
        "type": "object",
        "properties": {
            "criterion_id": criterion_id_schema,
            "status": {"type": "string", "enum": ["unchanged", *GOAL_CRITERION_STATUS_VALUES]},
            "note": {"type": "string", "maxLength": 1000},
            "evidence": {
                "type": "array",
                "items": _EVIDENCE_SCHEMA,
                "maxItems": 5,
            },
        },
        "required": ["criterion_id", "status", "note", "evidence"],
        "additionalProperties": False,
    }


def _decision_response_format(criteria_ids: Sequence[str]) -> dict[str, Any]:
    return strict_json_schema(
        "GoalCheckpointDecision",
        {
            "should_checkpoint": {"type": "boolean"},
            "outcome": {"type": "string", "enum": ["none", *_GOAL_CONTROLLER_CHECKPOINT_OUTCOME_VALUES]},
            "summary": {"type": "string", "maxLength": 1000},
            "status_message": {"type": "string", "maxLength": 1000},
            "attention_marker_kind": {"type": "string", "enum": ["none", *GOAL_ATTENTION_MARKER_KIND_VALUES]},
            "criterion_updates": {
                "type": "array",
                "items": _criterion_update_schema(criteria_ids),
                "maxItems": 20 if criteria_ids else 0,
            },
            "evidence": {
                "type": "array",
                "items": _EVIDENCE_SCHEMA,
                "maxItems": 10,
            },
        },
        [
            "should_checkpoint",
            "outcome",
            "summary",
            "status_message",
            "attention_marker_kind",
            "criterion_updates",
            "evidence",
        ],
    )


async def checkpoint_active_goal_after_run_best_effort(
    *,
    conversation_id: str,
    root_call_id: str,
    status: str,
    goal_id: str | None = None,
    expected_goal_version: int | None = None,
    user_id: str | None = None,
) -> None:
    """Schedule post-run active-goal projection without blocking the chat response."""
    try:
        if status != "completed":
            safe_increment("goal_controller.skipped", tags=["reason:run_status"])
            return
        if goal_id is None or expected_goal_version is None:
            safe_increment("goal_controller.skipped", tags=["reason:no_goal_context"])
            return
        if user_id is None:
            snapshot = await GoalService.get_goal(goal_id)
            user_id = snapshot.goal.created_by_user_id if snapshot is not None else None
        if user_id is None:
            safe_increment("goal_controller.skipped", tags=["reason:no_goal_owner"])
            return

        from framework.services.goal_checkpoint_jobs import enqueue_goal_checkpoint_after_run

        await enqueue_goal_checkpoint_after_run(
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            goal_id=goal_id,
            expected_goal_version=expected_goal_version,
            user_id=user_id,
        )
        safe_increment("goal_controller.scheduled")
    except Exception as exc:  # noqa: BLE001 - post-run checkpoint scheduling must not fail chat cleanup.
        safe_increment("goal_controller.schedule_failed")
        logger.warning(
            f"Failed to schedule goal checkpoint after run conversation_id={conversation_id} "
            f"root_call_id={root_call_id}: {exc}",
            exc_info=True,
        )


async def _checkpoint_active_goal_after_run(
    *,
    conversation_id: str,
    root_call_id: str,
    goal_id: str,
    expected_goal_version: int,
) -> None:
    try:
        result = await checkpoint_active_goal_after_completed_run_result(
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            goal_id=goal_id,
            expected_goal_version=expected_goal_version,
        )
        if result.checkpointed:
            await _continue_goal_after_checkpoint(result.snapshot)
        safe_increment("goal_controller.completed", tags=[f"outcome:{result.outcome}"])
    except Exception as exc:  # noqa: BLE001 - goal projection must not mask a completed chat turn
        safe_increment("goal_controller.failed")
        logger.warning(
            f"Failed to checkpoint active goal after run conversation_id={conversation_id} "
            f"root_call_id={root_call_id}: {exc}",
            exc_info=True,
        )


async def _continue_goal_after_checkpoint(snapshot: GoalSnapshot | None) -> None:
    if snapshot is None or snapshot.goal.status != "in_progress":
        return
    from framework.services.goal_progress_follow_up import run_goal_progress_follow_up

    progress_snapshot = await run_goal_progress_follow_up(snapshot)
    if progress_snapshot is None:
        logger.warning(
            "Goal progress follow-up returned no snapshot",
            data={"goal_id": snapshot.goal.id, "conversation_id": snapshot.goal.conversation_id},
        )
        return


async def checkpoint_active_goal_after_completed_run(
    *,
    conversation_id: str,
    root_call_id: str,
    goal_id: str,
    expected_goal_version: int,
    evaluator_func: GoalControllerEvaluator | None = None,
) -> GoalSnapshot | None:
    result = await checkpoint_active_goal_after_completed_run_result(
        conversation_id=conversation_id,
        root_call_id=root_call_id,
        goal_id=goal_id,
        expected_goal_version=expected_goal_version,
        evaluator_func=evaluator_func,
    )
    return result.snapshot if result.checkpointed else None


async def checkpoint_active_goal_after_completed_run_result(
    *,
    conversation_id: str,
    root_call_id: str,
    goal_id: str,
    expected_goal_version: int,
    evaluator_func: GoalControllerEvaluator | None = None,
) -> GoalCheckpointRunResult:
    """Record a controller checkpoint when the completed root run materially changed a goal."""
    idempotency_key = _idempotency_key(goal_id, root_call_id)
    if await GoalService.has_event_idempotency_key(goal_id, idempotency_key):
        safe_increment("goal_controller.skipped", tags=["reason:already_checkpointed"])
        return GoalCheckpointRunResult("already_checkpointed", await GoalService.get_goal(goal_id))

    snapshot = await GoalService.get_goal(goal_id)
    if snapshot is None:
        safe_increment("goal_controller.skipped", tags=["reason:missing_goal"])
        return GoalCheckpointRunResult("missing_goal")
    if snapshot.goal.conversation_id != conversation_id:
        safe_increment("goal_controller.skipped", tags=["reason:conversation_mismatch"])
        return GoalCheckpointRunResult("conversation_mismatch", snapshot)
    if snapshot.goal.status not in GOAL_ACTIVE_STATUSES:
        safe_increment("goal_controller.skipped", tags=["reason:stale_goal_context"])
        return GoalCheckpointRunResult("stale", snapshot)
    recent_events: list[GoalEventData] | None = None
    if snapshot.goal.version != expected_goal_version:
        version_bump_events = await GoalService.list_events_after_version(
            goal_id,
            after_version=expected_goal_version,
        )
        if _should_skip_stale_goal_context(snapshot, expected_goal_version, version_bump_events):
            safe_increment("goal_controller.skipped", tags=["reason:stale_goal_context"])
            return GoalCheckpointRunResult("stale", snapshot)

    parts = await ConversationService.get_conversation_parts(
        conversation_id,
        root_call_id=root_call_id,
        limit=None,
    )

    visible_turn = _visible_turn_messages(parts)
    if not visible_turn or not any(message.role == "assistant" for message in visible_turn):
        return GoalCheckpointRunResult("no_visible_turn", snapshot)
    if recent_events is None:
        recent_events = await GoalService.list_recent_events(goal_id, limit=20)
    evidence_sources = [
        *_turn_evidence_sources(parts, visible_turn),
        *_workflow_event_sources(recent_events),
    ]

    evaluator = evaluator_func or evaluate_goal_checkpoint
    decision = await evaluator(snapshot, visible_turn, evidence_sources)
    checkpoint = _decision_to_checkpoint(
        snapshot,
        decision,
        evidence_sources,
        root_call_id=root_call_id,
        idempotency_key=idempotency_key,
    )
    if checkpoint is None:
        return GoalCheckpointRunResult("noop", snapshot)
    return GoalCheckpointRunResult(
        "checkpointed",
        await GoalService.record_checkpoint(snapshot.goal.id, checkpoint),
    )


async def evaluate_goal_checkpoint(
    snapshot: GoalSnapshot,
    visible_turn: Sequence[GoalControllerTurnMessage],
    evidence_sources: Sequence[GoalControllerEvidenceSource],
) -> GoalControllerDecision:
    """Use a small structured-output LLM pass to decide whether to checkpoint the active goal."""
    criteria_ids = [criterion.id for criterion in snapshot.criteria]
    response = await LiteLLMService(default_model=DEFAULT_GOAL_CHECKPOINT_LLM_MODEL).create_chat_completion(
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _evaluation_prompt(snapshot, visible_turn, evidence_sources)},
        ],
        model=DEFAULT_GOAL_CHECKPOINT_LLM_MODEL,
        temperature=0,
        max_tokens=1400,
        stream=False,
        response_format=_decision_response_format(criteria_ids),
        tenant_id=get_tenant_id(),
        service_tier=get_background_service_tier(),
        context=LLMUsageContext(conversation_id=snapshot.goal.conversation_id),
    )
    return GoalControllerDecision.model_validate_json(_extract_response_text(response))


def _should_skip_stale_goal_context(
    snapshot: GoalSnapshot,
    expected_goal_version: int,
    recent_events: Sequence[GoalEventData],
) -> bool:
    if snapshot.goal.version == expected_goal_version:
        return False
    if snapshot.goal.version < expected_goal_version:
        return True
    versioned_events = [
        event for event in recent_events if event.to_version is not None and event.to_version > expected_goal_version
    ]
    if not versioned_events:
        return True
    return any(
        event.event_type not in _VERSION_BUMP_EVENTS_ALLOWED_FOR_CONTROLLER_RECHECK for event in versioned_events
    )


def _visible_turn_messages(parts: Sequence[ConversationPartData]) -> list[GoalControllerTurnMessage]:
    messages: list[GoalControllerTurnMessage] = []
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
            GoalControllerTurnMessage(
                id=part.id,
                role=role,
                content=_truncate(content, _MESSAGE_MAX_CHARS),
            )
        )
    return messages[-_MAX_TURN_MESSAGES:]


def _turn_evidence_sources(
    parts: Sequence[ConversationPartData],
    visible_turn: Sequence[GoalControllerTurnMessage],
) -> list[GoalControllerEvidenceSource]:
    sources = [
        GoalControllerEvidenceSource(
            source_type="conversation_part",
            id=message.id,
            summary=f"{message.role} message",
            content=message.content,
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
            GoalControllerEvidenceSource(
                source_type="tool_result",
                id=part.id,
                summary=f"{tool_name} {part.status or 'finished'}",
                content=_execution_part_content(part),
            )
        )
    return sources


def _workflow_event_sources(events: Sequence[GoalEventData]) -> list[GoalControllerEvidenceSource]:
    sources: list[GoalControllerEvidenceSource] = []
    for event in events:
        if event.actor_type != "workflow" and not event.event_type.startswith("continuation_"):
            continue
        summary = event.event_type.replace("_", " ")
        if event.source_event_id:
            summary = f"{summary} from {event.source_event_id}"
        sources.append(
            GoalControllerEvidenceSource(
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
        payload = part.error_info
    else:
        payload = part.content
    if payload is None:
        return None
    if isinstance(payload, str):
        return _truncate(payload, _MESSAGE_MAX_CHARS)
    return _truncate(json.dumps(payload, ensure_ascii=True, sort_keys=True, default=str), _MESSAGE_MAX_CHARS)


def _decision_to_checkpoint(
    snapshot: GoalSnapshot,
    decision: GoalControllerDecision,
    evidence_sources: Sequence[GoalControllerEvidenceSource],
    *,
    root_call_id: str,
    idempotency_key: str,
) -> GoalCheckpoint | None:
    if not decision.should_checkpoint:
        if (
            decision.outcome != "none"
            or _optional_text(decision.summary) is not None
            or _optional_text(decision.status_message) is not None
            or decision.attention_marker_kind != "none"
            or decision.criterion_updates
            or decision.evidence
        ):
            raise ValueError("noop decisions must use outcome='none' and empty checkpoint fields")
        return None
    if decision.outcome == "none":
        raise ValueError("goal controller decision requested a checkpoint with outcome='none'")

    valid_sources = {(source.source_type, source.id) for source in evidence_sources}
    return GoalCheckpoint(
        expected_version=snapshot.goal.version,
        outcome=cast(GoalCheckpointOutcome, decision.outcome),
        actor_type="system",
        actor_id=_ACTOR_ID,
        status_message=_optional_text(decision.status_message),
        summary=_optional_text(decision.summary),
        attention_marker_kind=_attention_marker_kind_from_decision(decision),
        criterion_updates=[
            update
            for update in (_criterion_update_from_decision(item, valid_sources) for item in decision.criterion_updates)
            if update is not None
        ],
        evidence=_evidence_list_from_decisions(decision.evidence, valid_sources),
        source_event_id=_bounded_source_event_id(root_call_id),
        idempotency_key=idempotency_key,
        metadata={"controller": _CONTROLLER_NAME, "root_call_id": root_call_id},
    )


def _attention_marker_kind_from_decision(decision: GoalControllerDecision) -> GoalAttentionMarkerKind | None:
    if decision.outcome != "ask_user":
        if decision.attention_marker_kind != "none":
            raise ValueError("attention_marker_kind must be 'none' unless outcome is 'ask_user'")
        return None
    if decision.attention_marker_kind == "none":
        return "needs_reply"
    return cast(GoalAttentionMarkerKind, decision.attention_marker_kind)


def _criterion_update_from_decision(
    decision: GoalControllerCriterionDecision,
    valid_sources: set[tuple[str, str]],
) -> GoalCriterionUpdate | None:
    status = None if decision.status == "unchanged" else cast(GoalCriterionStatus, decision.status)
    note = _optional_text(decision.note)
    evidence = _evidence_list_from_decisions(decision.evidence, valid_sources)
    if status in {"satisfied", "failed"} and not evidence:
        raise ValueError(
            f"goal controller criterion update {decision.criterion_id!r} requires evidence for status {status!r}"
        )
    if status is None and note is None and not evidence:
        return None
    return GoalCriterionUpdate(
        criterion_id=decision.criterion_id,
        status=status,
        note=note,
        evidence=evidence,
    )


def _evidence_from_decision(
    decision: GoalControllerEvidenceDecision,
    valid_sources: set[tuple[str, str]],
) -> GoalEvidence:
    source = (decision.source_type, decision.source_id)
    if source not in valid_sources:
        raise ValueError(f"goal controller evidence source {source!r} is not available for this turn")
    return GoalEvidence(
        source_type=decision.source_type,
        source_id=decision.source_id,
        summary=decision.summary.strip(),
    )


def _evidence_list_from_decisions(
    decisions: Sequence[GoalControllerEvidenceDecision],
    valid_sources: set[tuple[str, str]],
) -> list[GoalEvidence]:
    return [_evidence_from_decision(decision, valid_sources) for decision in decisions]


def _evaluation_prompt(
    snapshot: GoalSnapshot,
    visible_turn: Sequence[GoalControllerTurnMessage],
    evidence_sources: Sequence[GoalControllerEvidenceSource],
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
        raise ValueError("goal controller LLM response did not include choices")
    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", None) if message is not None else None
    if not isinstance(content, str) or not content:
        raise ValueError("goal controller LLM response did not include message content")
    return content


def _optional_text(value: str) -> str | None:
    stripped = value.strip()
    return stripped or None


def _bounded_source_event_id(root_call_id: str) -> str:
    candidate = f"conversation_run:{root_call_id}"
    if len(candidate) <= _ID_MAX_CHARS:
        return candidate
    return f"conversation_run:{_SOURCE_EVENT_HASH_PREFIX}{_short_hash(candidate)}"


def _idempotency_key(goal_id: str, root_call_id: str) -> str:
    return f"goal_checkpoint:{_short_hash(f'{goal_id}|controller_run|{root_call_id}')}"


def _short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _truncate(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[: max_chars - 3].rstrip() + "..."


_SYSTEM_PROMPT = """\
You are AgentFlow's goal verifier and checkpoint coach. Decide whether the
latest visible conversation turn deserves a controller-authored checkpoint for
the active goal.

Return JSON only. Set should_checkpoint=false with outcome="none" when the turn
does not materially change progress, evidence, risk, user attention, or the next
durable lifecycle state.

Rules:
- Cite only ids from evidence_sources. Match each cited source_type and source_id exactly.
- Use conversation_part evidence for user/assistant messages, tool_result evidence for tool outputs,
  and workflow_event evidence for tool-owned continuation callbacks.
- Do not invent facts, external events, tool results, hidden state, or completed work.
- The main agent owns intentional state updates; your job is to verify the visible turn and record a corrective
  checkpoint when it did not already persist material progress or drifted from the goal.
- Use outcome to record the durable lifecycle state: continue, ask_user, block, complete, or cancel.
- If the assistant made ordinary progress and can keep going, use outcome="continue".
- If the assistant appears to need approval, authorization, review, validation, missing details, or a choice, use
  outcome="ask_user" and explain the needed user-owned action in status_message.
- If the assistant is drifting from the goal or stated plan, use status_message to coach it back to the next
  bounded step.
- Do not infer external waiting from assistant prose. External wait state is real only with successful goal wait
  tool_result or workflow_event evidence.
- If the objective or criteria require a delay, scheduled follow-up, external event, reply, webhook, workflow, or
  waiting for the real world, require tool_result or workflow_event evidence before treating that wait as real progress.
- If the assistant claims it is watching, monitoring, waiting for a reply, will continue later, or has waited, require
  continuation evidence before treating that claim as real progress.
- Without continuation evidence, do not summarize wait-related criteria as satisfied and do not recommend completion
  for wait-related goals.
- Use "complete" only when the visible turn proves the goal is done and every criterion is now satisfied or skipped.
- Use "cancel" only when the user or assistant clearly cancelled the goal.
- summary should say what changed in the progress overview. Use "" when nothing changed.
- status_message should be user-visible current state, drift correction, or next owner; otherwise use "".
- Do not include internal ids, adapter names, callback jargon, or raw tool details in summary or status_message.
- attention_marker_kind must be "none" unless outcome is ask_user.
- For ask_user, set attention_marker_kind to "needs_approval" when the user must approve or authorize,
  "needs_review" when the user must review or validate something, otherwise "needs_reply".
"""
