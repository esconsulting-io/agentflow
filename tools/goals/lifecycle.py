"""Agent-facing goal lifecycle tools."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from framework import ToolRuntimeContext
from framework.context.tool_context import get_tenant_id
from framework.decorators.tool import tool
from framework.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY, goal_budget_context_payload
from framework.goals.feature_policy import GoalFeatureDisabledError, require_goal_feature_enabled
from framework.goals.knowledge_base_context import (
    GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY,
    goal_knowledge_base_scope_payload,
)
from framework.goals.models import (
    CRITERION_TITLE_MAX_CHARS,
    GOAL_JOURNAL_MAX_CHARS,
    OBJECTIVE_MAX_CHARS,
    SUMMARY_MAX_CHARS,
    GoalAttentionMarkerKind,
    GoalCheckpoint,
    GoalCheckpointOutcome,
    GoalCreate,
    GoalCriterionDraft,
    GoalCriterionStatus,
    GoalCriterionUpdate,
    GoalDetailsUpdate,
    GoalEvidence,
    GoalEvidenceSourceType,
    StrictBool,
)
from framework.goals.outbound_actions import DEFAULT_GOAL_AUTONOMY, GOAL_AUTONOMY_METADATA_KEY
from framework.services.goal_service import ActiveGoalConflictError, GoalNotFoundError, GoalService, GoalServiceError
from tools.goals._tool_helpers import _runtime_id, _tool_error

ObjectiveInput = Annotated[str, Field(min_length=1, max_length=OBJECTIVE_MAX_CHARS)]
OptionalObjectiveInput = Annotated[str | None, Field(default=None, min_length=1, max_length=OBJECTIVE_MAX_CHARS)]
SummaryInput = Annotated[str, Field(min_length=1, max_length=SUMMARY_MAX_CHARS)]
OptionalSummaryInput = Annotated[str | None, Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)]
GoalDeadlineInput = Annotated[
    datetime | None,
    Field(
        default=None,
        description=(
            "Optional true goal due date as a UTC-naive datetime. Leave null for reply-or-timeout races, short "
            "timers, reminders, check-ins, and any wait the goal should execute through delay, wait_until, or "
            "wait_for_any after the goal is active."
        ),
    ),
]
CriterionTitleInput = Annotated[str, Field(min_length=1, max_length=CRITERION_TITLE_MAX_CHARS)]
JournalInput = Annotated[str, Field(min_length=1, max_length=GOAL_JOURNAL_MAX_CHARS)]
JsonObjectInput = Annotated[dict[str, Any] | None, Field(default=None)]
AgentGoalCheckpointOutcome = Literal["continue", "ask_user", "block", "complete", "cancel"]


class GoalCriterionLifecycleUpdate(BaseModel):
    """One existing criterion update requested by the agent."""

    model_config = ConfigDict(extra="forbid")

    criterion_id: str = Field(min_length=1, max_length=255)
    status: GoalCriterionStatus | None = None
    note: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)
    evidence_summary: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)


class GoalEvidenceInput(BaseModel):
    """Evidence supplied by the agent for a goal checkpoint."""

    model_config = ConfigDict(extra="forbid")

    source_type: GoalEvidenceSourceType
    source_id: str = Field(min_length=1, max_length=255)
    summary: str = Field(min_length=1, max_length=SUMMARY_MAX_CHARS)
    metadata: dict[str, Any] = Field(default_factory=dict)


class GoalCriterionCheckpointUpdate(BaseModel):
    """One criterion update with explicit evidence and metadata."""

    model_config = ConfigDict(extra="forbid")

    criterion_id: str = Field(min_length=1, max_length=255)
    status: GoalCriterionStatus | None = None
    note: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)
    evidence: list[GoalEvidenceInput] = Field(default_factory=list, max_length=20)
    metadata: dict[str, Any] = Field(default_factory=dict)


def _require_goal_feature(tool_name: str) -> None:
    try:
        require_goal_feature_enabled(get_tenant_id())
    except GoalFeatureDisabledError as exc:
        raise _tool_error(tool_name, str(exc)) from exc


def _criterion_drafts(values: list[str] | None, *, tool_name: str) -> list[GoalCriterionDraft]:
    if not values:
        return []
    if len(values) > 50:
        raise _tool_error(tool_name, "criteria cannot include more than 50 items")
    try:
        return [GoalCriterionDraft(title=value) for value in values]
    except ValueError as exc:
        raise _tool_error(tool_name, str(exc)) from exc


def _evidence(summary: str, *, source_id: str) -> GoalEvidence:
    return GoalEvidence(source_type="conversation_part", source_id=source_id, summary=summary)


def _evidence_input(value: GoalEvidenceInput | dict[str, Any], *, tool_name: str) -> GoalEvidenceInput:
    if isinstance(value, GoalEvidenceInput):
        return value
    try:
        return GoalEvidenceInput.model_validate(value)
    except ValueError as exc:
        raise _tool_error(tool_name, str(exc)) from exc


def _evidence_inputs(
    values: list[GoalEvidenceInput | dict[str, Any]] | None,
    *,
    tool_name: str,
) -> list[GoalEvidence]:
    if not values:
        return []
    if len(values) > 20:
        raise _tool_error(tool_name, "evidence cannot include more than 20 items")
    try:
        return [
            GoalEvidence(
                source_type=item.source_type,
                source_id=item.source_id,
                summary=item.summary,
                metadata=item.metadata,
            )
            for item in (_evidence_input(value, tool_name=tool_name) for value in values)
        ]
    except ValueError as exc:
        raise _tool_error(tool_name, str(exc)) from exc


def _criterion_updates(
    values: list[GoalCriterionLifecycleUpdate | dict[str, Any]] | None,
    *,
    tool_name: str,
    source_id: str,
) -> list[GoalCriterionUpdate]:
    if not values:
        return []
    if len(values) > 50:
        raise _tool_error(tool_name, "criterion updates cannot include more than 50 items")
    updates: list[GoalCriterionUpdate] = []
    for raw_item in values:
        try:
            item = (
                raw_item
                if isinstance(raw_item, GoalCriterionLifecycleUpdate)
                else GoalCriterionLifecycleUpdate.model_validate(raw_item)
            )
            evidence = [_evidence(item.evidence_summary, source_id=source_id)] if item.evidence_summary else []
            updates.append(
                GoalCriterionUpdate(
                    criterion_id=item.criterion_id,
                    status=item.status,
                    note=item.note,
                    evidence=evidence,
                )
            )
        except ValueError as exc:
            raise _tool_error(tool_name, str(exc)) from exc
    return updates


def _checkpoint_criterion_updates(
    values: list[GoalCriterionCheckpointUpdate | dict[str, Any]] | None,
    *,
    tool_name: str,
) -> list[GoalCriterionUpdate]:
    if not values:
        return []
    if len(values) > 50:
        raise _tool_error(tool_name, "criterion updates cannot include more than 50 items")
    updates: list[GoalCriterionUpdate] = []
    for raw_item in values:
        try:
            item = (
                raw_item
                if isinstance(raw_item, GoalCriterionCheckpointUpdate)
                else GoalCriterionCheckpointUpdate.model_validate(raw_item)
            )
            updates.append(
                GoalCriterionUpdate(
                    criterion_id=item.criterion_id,
                    status=item.status,
                    note=item.note,
                    evidence=_evidence_inputs(item.evidence, tool_name=tool_name),
                    metadata=item.metadata,
                )
            )
        except ValueError as exc:
            raise _tool_error(tool_name, str(exc)) from exc
    return updates


def _json_object(value: dict[str, Any] | None, *, tool_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _tool_error(tool_name, "metadata must be a JSON object")
    return dict(value)


def _optional_summary(value: str | None, *, field_name: str, tool_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or value.strip() != value:
        raise _tool_error(tool_name, f"{field_name} must be a non-empty exact string")
    if len(value) > SUMMARY_MAX_CHARS:
        raise _tool_error(tool_name, f"{field_name} cannot exceed {SUMMARY_MAX_CHARS} characters")
    return value


def _goal_deadline(value: datetime | None, *, tool_name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None and value.utcoffset() is not None:
        raise _tool_error(
            tool_name,
            "deadline_at must be UTC-naive without timezone info. Omit deadline_at for short reply/time waits and "
            "use delay, wait_until, or wait_for_any after the goal is active.",
        )
    return value


async def _active_goal_context(runtime: ToolRuntimeContext, *, tool_name: str) -> tuple[str, str, str, Any]:
    conversation_id = _runtime_id(runtime.conversation.conversation_id, "conversation_id", tool_name)
    user_id = _runtime_id(runtime.identity.user_id, "user_id", tool_name)
    call_id = _runtime_id(runtime.execution.call_id, "call_id", tool_name)
    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        raise _tool_error(tool_name, f"{tool_name} requires an active goal in this conversation")
    return conversation_id, user_id, call_id, snapshot


def _snapshot_response(snapshot: Any) -> dict[str, Any]:
    return {
        "goal_id": snapshot.goal.id,
        "conversation_id": snapshot.goal.conversation_id,
        "status": snapshot.goal.status,
        "version": snapshot.goal.version,
        "objective": snapshot.goal.objective,
        "criteria_count": len(snapshot.criteria),
    }


@tool(
    name="start_goal",
    label="Start Goal",
    description=(
        "Create and activate a durable goal when the user asks you to own, track, or follow up on ongoing work, "
        "or after confirming a multi-day or external-dependency responsibility."
    ),
    tags=["goal", "lifecycle"],
    group="Goals",
    icon="agentic-playbook",
    progress_updates=(("goal_starting", "Starting a goal..."),),
)
async def start_goal(
    objective: ObjectiveInput,
    criteria: list[CriterionTitleInput] | None = None,
    deadline_at: GoalDeadlineInput = None,
    operating_boundaries: OptionalSummaryInput = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Start a conversation goal from inside the agent turn."""
    tool_name = "start_goal"
    conversation_id = _runtime_id(runtime.conversation.conversation_id, "conversation_id", tool_name)
    user_id = _runtime_id(runtime.identity.user_id, "user_id", tool_name)
    call_id = _runtime_id(runtime.execution.call_id, "call_id", tool_name)
    _require_goal_feature(tool_name)
    metadata: dict[str, Any] = {
        GOAL_AUTONOMY_METADATA_KEY: DEFAULT_GOAL_AUTONOMY,
        "created_by": "agent_tool",
        "tool_call_id": call_id,
    }
    if runtime.budget_context is None:
        raise _tool_error(tool_name, "start_goal requires the trusted budget context for this turn")
    metadata[GOAL_BUDGET_CONTEXT_METADATA_KEY] = goal_budget_context_payload(runtime.budget_context)
    if runtime.resources.knowledge_base_scope is not None:
        metadata[GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY] = goal_knowledge_base_scope_payload(
            runtime.resources.knowledge_base_scope
        )
    boundaries = _optional_summary(operating_boundaries, field_name="operating_boundaries", tool_name=tool_name)
    if boundaries is not None:
        metadata["operating_boundaries"] = boundaries
    try:
        snapshot = await GoalService.create_goal(
            GoalCreate(
                conversation_id=conversation_id,
                objective=objective,
                created_by_user_id=user_id,
                actor_type="agent",
                actor_id=call_id,
                deadline_at=_goal_deadline(deadline_at, tool_name=tool_name),
                criteria=_criterion_drafts(criteria, tool_name=tool_name),
                metadata=metadata,
            )
        )
    except ActiveGoalConflictError as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    except GoalServiceError as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    return {"result": "created", "follow_up_status": "current_turn", **_snapshot_response(snapshot)}


@tool(
    name="update_goal_criteria",
    label="Update Goal Criteria",
    description="Add new criteria or retire/update existing criteria for the active goal.",
    tags=["goal", "criteria"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    progress_updates=(("goal_criteria_updating", "Updating goal criteria..."),),
)
async def update_goal_criteria(
    summary: SummaryInput,
    added_criteria: list[CriterionTitleInput] | None = None,
    updates: list[GoalCriterionLifecycleUpdate] | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Evolve acceptance criteria for the active goal."""
    tool_name = "update_goal_criteria"
    conversation_id = _runtime_id(runtime.conversation.conversation_id, "conversation_id", tool_name)
    call_id = _runtime_id(runtime.execution.call_id, "call_id", tool_name)
    _require_goal_feature(tool_name)
    message_id = runtime.conversation.message_id
    source_id = call_id if message_id is None else _runtime_id(message_id, "message_id", tool_name)
    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        raise _tool_error(tool_name, "update_goal_criteria requires an active goal in this conversation")
    try:
        updated = await GoalService.update_goal_criteria(
            snapshot.goal.id,
            expected_version=snapshot.goal.version,
            triggered_by_id=call_id,
            summary=summary,
            added_criteria=_criterion_drafts(added_criteria, tool_name=tool_name),
            criterion_updates=_criterion_updates(updates, tool_name=tool_name, source_id=source_id),
            idempotency_key=f"goal_criteria_update:{snapshot.goal.id}:{call_id}",
        )
    except (GoalNotFoundError, GoalServiceError) as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    return {"result": "updated", **_snapshot_response(updated)}


@tool(
    name="update_goal",
    label="Update Goal",
    description="Update the active goal's objective, deadline, or operating boundaries without changing its status.",
    tags=["goal", "lifecycle"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    progress_updates=(("goal_updating", "Updating the goal..."),),
)
async def update_goal(
    summary: SummaryInput,
    objective: OptionalObjectiveInput = None,
    deadline_at: GoalDeadlineInput = None,
    clear_deadline: StrictBool = False,
    operating_boundaries: OptionalSummaryInput = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Update the active goal definition from inside an agent turn."""
    tool_name = "update_goal"
    conversation_id, _user_id, call_id, snapshot = await _active_goal_context(runtime, tool_name=tool_name)
    _require_goal_feature(tool_name)
    metadata: dict[str, Any] = {}
    boundaries = _optional_summary(operating_boundaries, field_name="operating_boundaries", tool_name=tool_name)
    if boundaries is not None:
        metadata["operating_boundaries"] = boundaries
    try:
        updated = await GoalService.update_goal_details(
            snapshot.goal.id,
            GoalDetailsUpdate(
                expected_version=snapshot.goal.version,
                actor_type="agent",
                actor_id=call_id,
                summary=summary,
                objective=objective,
                deadline_at=_goal_deadline(deadline_at, tool_name=tool_name),
                clear_deadline=clear_deadline,
                metadata=metadata,
                idempotency_key=f"goal_update:{snapshot.goal.id}:{call_id}",
            ),
        )
    except (ValueError, GoalNotFoundError, GoalServiceError) as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    response = {"result": "updated", **_snapshot_response(updated)}
    response["conversation_id"] = conversation_id
    return response


@tool(
    name="update_goal_journal",
    label="Update Goal Journal",
    description="Replace the compact working journal the active goal should carry into future turns.",
    tags=["goal", "journal"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    progress_updates=(("goal_journal_updating", "Updating goal journal..."),),
)
async def update_goal_journal(
    summary: SummaryInput,
    journal: JournalInput,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Persist compact working memory for the active goal."""
    tool_name = "update_goal_journal"
    conversation_id, _user_id, call_id, snapshot = await _active_goal_context(runtime, tool_name=tool_name)
    _require_goal_feature(tool_name)
    try:
        updated = await GoalService.update_goal_journal(
            snapshot.goal.id,
            expected_version=snapshot.goal.version,
            triggered_by_id=call_id,
            summary=summary,
            journal=journal,
            idempotency_key=f"goal_journal_update:{snapshot.goal.id}:{call_id}",
        )
    except (GoalNotFoundError, GoalServiceError) as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    response = {"result": "journal_updated", **_snapshot_response(updated)}
    response["conversation_id"] = conversation_id
    return response


@tool(
    name="cancel_wait",
    label="Cancel Goal Wait",
    description=(
        "Use cancel_wait only when the most recent goal_transition event lists a durable wait under Active waits "
        "that new input or evidence made moot. "
        "Artifact review actions resolve their own review wait; do not cancel them here."
    ),
    tags=["goal", "wait", "lifecycle"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    progress_updates=(("goal_wait_cancelling", "Cancelling the goal wait..."),),
)
async def cancel_wait(
    reason: SummaryInput,
    metadata: JsonObjectInput = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Cancel active durable continuations so the agent can checkpoint the newly actionable goal state."""
    tool_name = "cancel_wait"
    conversation_id, _user_id, call_id, snapshot = await _active_goal_context(runtime, tool_name=tool_name)
    _require_goal_feature(tool_name)
    try:
        active_continuations = [
            continuation
            for continuation in await GoalService.list_continuations(snapshot.goal.id, limit=20)
            if continuation.status == "active"
        ]
        if not active_continuations:
            raise GoalServiceError("cancel_wait requires an active durable wait for the current goal")
        cancelled = []
        for continuation in active_continuations:
            closed = await GoalService.close_continuation(
                continuation.id,
                status="cancelled",
                actor_type="agent",
                actor_id=call_id,
            )
            if closed is not None:
                cancelled.append(closed)
    except GoalServiceError as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    response = {
        "result": "wait_cancelled",
        "reason": reason,
        "cancelled_continuations": len(cancelled),
        "next_step": "checkpoint_goal",
        **_snapshot_response(snapshot),
    }
    response["conversation_id"] = conversation_id
    response["metadata"] = _json_object(metadata, tool_name=tool_name)
    response["triggered_by_id"] = call_id
    return response


@tool(
    name="checkpoint_goal",
    label="Checkpoint Goal",
    description=(
        "Record an explicit progress, block, ask-user, cancel, or completion checkpoint for the active goal. "
        "While a durable continuation is active, `continue` is not a valid outcome — let the wait fire, or "
        "`cancel_wait` first."
    ),
    tags=["goal", "checkpoint"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    progress_updates=(("goal_checkpointing", "Checkpointing the goal..."),),
)
async def checkpoint_goal(
    outcome: AgentGoalCheckpointOutcome,
    summary: OptionalSummaryInput = None,
    status_message: OptionalSummaryInput = None,
    criterion_updates: list[GoalCriterionCheckpointUpdate] | None = None,
    evidence: list[GoalEvidenceInput] | None = None,
    attention_marker_kind: GoalAttentionMarkerKind | None = None,
    metadata: JsonObjectInput = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Persist an explicit checkpoint using the goal domain transition rules."""
    return await _record_checkpoint_tool(
        tool_name="checkpoint_goal",
        outcome=outcome,
        summary=summary,
        status_message=status_message,
        criterion_updates=criterion_updates,
        evidence=evidence,
        attention_marker_kind=attention_marker_kind,
        metadata=metadata,
        runtime=runtime,
    )


@tool(
    name="complete_goal",
    label="Complete Goal",
    description="Mark the active goal complete only when completion-grade evidence is available.",
    tags=["goal", "complete"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    progress_updates=(("goal_completing", "Completing the goal..."),),
)
async def complete_goal(
    summary: SummaryInput,
    evidence: list[GoalEvidenceInput],
    criterion_updates: list[GoalCriterionCheckpointUpdate] | None = None,
    metadata: JsonObjectInput = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Complete the active goal with evidence."""
    return await _record_checkpoint_tool(
        tool_name="complete_goal",
        outcome="complete",
        summary=summary,
        status_message=None,
        criterion_updates=criterion_updates,
        evidence=evidence,
        attention_marker_kind=None,
        metadata=metadata,
        runtime=runtime,
    )


async def _record_checkpoint_tool(
    *,
    tool_name: str,
    outcome: GoalCheckpointOutcome,
    summary: str | None,
    status_message: str | None,
    criterion_updates: list[GoalCriterionCheckpointUpdate] | None,
    evidence: list[GoalEvidenceInput] | None,
    attention_marker_kind: GoalAttentionMarkerKind | None,
    metadata: dict[str, Any] | None,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    conversation_id, _user_id, call_id, snapshot = await _active_goal_context(runtime, tool_name=tool_name)
    _require_goal_feature(tool_name)
    try:
        if outcome == "continue" and snapshot.goal.status == "waiting":
            active_continuations = [
                continuation
                for continuation in await GoalService.list_continuations(snapshot.goal.id, limit=20)
                if continuation.status == "active"
            ]
            if active_continuations:
                raise GoalServiceError(
                    "Cannot continue a waiting goal while a durable continuation is still active; wait for the "
                    "continuation callback, use cancel_wait if new evidence makes the wait moot, or record a "
                    "user-attention, blocked, cancelled, or completed checkpoint."
                )
        checkpoint = GoalCheckpoint(
            expected_version=snapshot.goal.version,
            outcome=outcome,
            actor_type="agent",
            actor_id=call_id,
            summary=summary,
            status_message=status_message,
            criterion_updates=_checkpoint_criterion_updates(criterion_updates, tool_name=tool_name),
            evidence=_evidence_inputs(evidence, tool_name=tool_name),
            idempotency_key=f"goal_checkpoint:{tool_name}:{snapshot.goal.id}:{call_id}",
            attention_marker_kind=attention_marker_kind,
            metadata=_json_object(metadata, tool_name=tool_name),
        )
        updated = await GoalService.record_checkpoint(snapshot.goal.id, checkpoint)
    except (ValueError, GoalNotFoundError, GoalServiceError) as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    response = {"result": "checkpointed", "outcome": outcome, **_snapshot_response(updated)}
    response["conversation_id"] = conversation_id
    return response


@tool(
    name="reopen_goal",
    label="Reopen Goal",
    description="Reopen the latest completed or cancelled goal when new evidence shows the work is active again.",
    tags=["goal", "lifecycle"],
    group="Goals",
    icon="agentic-playbook",
    progress_updates=(("goal_reopening", "Reopening the goal..."),),
)
async def reopen_goal(
    reason: SummaryInput,
    evidence_summary: SummaryInput,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Reopen the latest terminal goal in this conversation."""
    tool_name = "reopen_goal"
    conversation_id = _runtime_id(runtime.conversation.conversation_id, "conversation_id", tool_name)
    user_id = _runtime_id(runtime.identity.user_id, "user_id", tool_name)
    call_id = _runtime_id(runtime.execution.call_id, "call_id", tool_name)
    _require_goal_feature(tool_name)
    try:
        snapshot = await GoalService.reopen_conversation_goal(
            conversation_id,
            triggered_by_id=call_id,
            run_user_id=user_id,
            status_message=reason,
            evidence=[_evidence(evidence_summary, source_id=call_id)],
            triggered_by_type="agent",
        )
    except (GoalNotFoundError, GoalServiceError) as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    return {"result": "reopened", "requested_by_user_id": user_id, **_snapshot_response(snapshot)}
