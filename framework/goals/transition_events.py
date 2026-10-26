"""Deterministic rendering of durable goal state transitions.

Goal state used to reach the model as an ``<active_goal_context>`` block
rebuilt on every request and placed ahead of the conversation history. That
slot changed bytes whenever anything about the goal moved and, because the
provider hoists the trailing runtime system message into the cached prefix,
every goal-mode request re-read that prefix from scratch (measured in
`docs/context-ledger-decisions.md`, row A1).

State now reaches the model as ``<goal_transition>`` conversation events
written where the transition actually happens, in the goal service. A persisted
event never changes again, so the prefix it belongs to keeps caching, and the
event stream additionally gives the model the goal timeline the per-turn
snapshot never had: every event carries the full state as of that moment, so
the most recent one is the current state.

Rendering here is a pure function of durable rows. It never reads a clock:
every timestamp printed is a column value, and the moment a transition happened
is carried by the ``<sent_at/>`` anchor the history rebuilder stamps on the
event's own part. That is what makes a rebuilt history byte-stable.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
import hashlib

from framework.goals.metadata import GOAL_JOURNAL_METADATA_KEY
from framework.goals.models import (
    GoalContinuationData,
    GoalCriterionData,
    GoalEventType,
    GoalEvidence,
    GoalRunData,
    GoalRunStatus,
    GoalSnapshot,
)

GOAL_TRANSITION_BLOCK_NAME = "goal_transition"

_MAX_RENDERED_EVIDENCE_PER_CRITERION = 5
_CRITERIA_OPEN_STATUSES = frozenset({"pending", "in_progress"})
_NO_CRITERIA_SUMMARY = (
    "no success criteria yet — define them with update_goal_criteria before substantive work; "
    "completion is impossible without criteria"
)

# One display per lifecycle event. ``checkpointed`` is resolved from the state
# it lands in instead, because that is the transition the model reasons about:
# progressed, needs attention, blocked, completed, cancelled.
_EVENT_DISPLAY: dict[GoalEventType, str] = {
    "created": "Goal started",
    "paused": "Goal paused",
    "resumed": "Goal resumed",
    "reopened": "Goal reopened",
    "archived": "Goal archived",
    "criteria_updated": "Goal criteria updated",
    "details_updated": "Goal details updated",
    "journal_updated": "Goal journal updated",
    "continuation_started": "Goal wait armed",
    "continuation_closed": "Goal wait closed",
    "continuation_requested": "Goal wait fired",
    "continuation_ignored": "Goal wait ignored",
    "drift_flagged": "Goal drift flagged",
}

_CHECKPOINT_STATUS_DISPLAY: dict[GoalRunStatus, str] = {
    "in_progress": "Goal progressed",
    "waiting": "Goal is waiting",
    "blocked": "Goal blocked",
    "paused": "Goal paused",
    "completed": "Goal completed",
    "cancelled": "Goal cancelled",
}


@dataclass(frozen=True, slots=True)
class GoalTransitionState:
    """Everything a transition event renders about a goal, as of one instant.

    ``attention_kind`` is the kind of the goal's active attention marker, read
    from the projected marker row rather than re-derived, so a checkpoint that
    asked for ``needs_reply`` and one that asked for ``needs_review`` render
    differently and a resolved marker renders as no attention at all.

    ``continuations`` is whatever the caller loaded for the goal, in any status.
    ``_active_wait_lines`` is the single owner of which of them the model sees,
    so a caller cannot change what "Active waits" means by filtering (or not
    filtering) before it gets here.
    """

    snapshot: GoalSnapshot
    continuations: tuple[GoalContinuationData, ...] = ()
    attention_kind: str | None = None


@dataclass(frozen=True, slots=True)
class GoalTransitionEvent:
    """One rendered transition, ready for the system-event write path."""

    trigger_display: str
    body: str
    state_digest: str


def render_goal_state(state: GoalTransitionState) -> str:
    """Render the model-visible goal state carried by every transition event.

    Deliberately excluded: the goal row's ``version``, ``updated_at``, and row
    ids. ``version`` is an optimistic-concurrency token, not goal state, and it
    advances on every write — printing it would make every no-op mutation look
    like a change and defeat the edge-triggering below.
    """
    goal = state.snapshot.goal
    lines = [
        f"Objective: {goal.objective}",
        f"Status: {goal.status}",
    ]
    if goal.archived_at is not None:
        lines.append("Archived: yes")
    lines.append(f"Progress: {_progress_summary(state.snapshot.criteria)}")
    if state.attention_kind is not None:
        lines.append(f"Needs attention: {state.attention_kind}")
    if goal.current_status_message:
        lines.append(f"Status message: {goal.current_status_message}")
    if goal.current_summary:
        lines.append(f"Summary: {goal.current_summary}")
    boundaries = _metadata_string(goal, "operating_boundaries")
    if boundaries is not None:
        lines.append(f"Operating boundaries: {boundaries}")
    if goal.deadline_at is not None:
        lines.append(f"Deadline: {goal.deadline_at.isoformat()}")
    lines.append(f"Opened: {goal.created_at.isoformat()}")
    lines.extend(_criteria_lines(state.snapshot.criteria))
    lines.extend(_waiting_on_artifact_lines(goal))
    lines.extend(_active_wait_lines(state.continuations))
    lines.extend(_journal_lines(goal))
    return "\n".join(lines)


def goal_state_digest(rendered_state: str) -> str:
    """Fingerprint one rendered goal state.

    Stored on each transition event so the next transition can ask "did the
    model-visible state actually change" against what was *persisted*, rather
    than against a snapshot taken before the mutation. The difference matters:
    a pre-mutation snapshot says nothing about whether the event describing the
    previous change ever reached history, so a failed write stayed invisible
    forever. Comparing against the last persisted digest makes the next
    transition carry the missed state.
    """
    return hashlib.sha256(rendered_state.encode("utf-8")).hexdigest()


def render_goal_transition(
    *,
    event_type: GoalEventType,
    previous_state_digest: str | None,
    after: GoalTransitionState,
    detail_lines: Sequence[str] = (),
    force: bool = False,
    trigger_display: str | None = None,
) -> GoalTransitionEvent | None:
    """Render one transition, or ``None`` when nothing model-visible changed.

    Edge-triggered on purpose. The deleted block re-rendered identical status
    for however many turns the goal sat still; events must not reproduce that
    as history spam. A mutation that leaves the rendered state byte-identical
    (a no-op checkpoint, a journal rewritten to the same text) persists
    nothing.

    ``previous_state_digest`` is the digest carried by the newest goal
    transition event already in the conversation, or ``None`` when the goal has
    none yet.

    ``force`` renders unconditionally. Two callers need it and both have a
    reason the state rendering cannot express: a drift flag changes no durable
    goal field but its findings are the entire point of the event, and the
    periodic re-anchor exists precisely to repeat unchanged state at a newer
    position in a long conversation. Previously the drift caller reached this
    by passing the same state as both ``before`` and ``after``, which reads as
    an accident rather than an intent.

    ``trigger_display`` overrides the line derived from ``event_type`` for
    events that are not a lifecycle transition.
    """
    rendered_after = render_goal_state(after)
    digest = goal_state_digest(rendered_after)
    details = [line for line in detail_lines if line]
    if not force and not details and previous_state_digest == digest:
        return None
    display = trigger_display if trigger_display is not None else _transition_display(event_type, after)
    return GoalTransitionEvent(
        trigger_display=display,
        body="\n".join([display, *details, "", rendered_after]),
        state_digest=digest,
    )


def _transition_display(event_type: GoalEventType, after: GoalTransitionState) -> str:
    if event_type != "checkpointed":
        return _EVENT_DISPLAY[event_type]
    if after.attention_kind is not None:
        return f"Goal needs attention ({after.attention_kind})"
    return _CHECKPOINT_STATUS_DISPLAY[after.snapshot.goal.status]


def _progress_summary(criteria: Sequence[GoalCriterionData]) -> str:
    if not criteria:
        return _NO_CRITERIA_SUMMARY
    satisfied = sum(1 for criterion in criteria if criterion.status == "satisfied")
    skipped = sum(1 for criterion in criteria if criterion.status == "skipped")
    failed = sum(1 for criterion in criteria if criterion.status == "failed")
    open_count = sum(1 for criterion in criteria if criterion.status in _CRITERIA_OPEN_STATUSES)
    summary = f"{satisfied}/{len(criteria)} criteria satisfied"
    extras = [
        f"{count} {label}" for count, label in ((open_count, "open"), (skipped, "skipped"), (failed, "failed")) if count
    ]
    return f"{summary} ({', '.join(extras)})" if extras else summary


def _criteria_lines(criteria: Sequence[GoalCriterionData]) -> list[str]:
    if not criteria:
        return []
    lines = ["Criteria:"]
    for criterion in sorted(criteria, key=lambda item: (item.ordinal, item.id)):
        lines.append(f"- [{criterion.status}] {criterion.title}")
        if criterion.note:
            lines.append(f"  note: {criterion.note}")
        rendered = criterion.evidence[-_MAX_RENDERED_EVIDENCE_PER_CRITERION:]
        omitted = len(criterion.evidence) - len(rendered)
        if omitted > 0:
            lines.append(f"  evidence omitted: {omitted}")
        lines.extend(f"  evidence: {_evidence_line(evidence)}" for evidence in rendered)
    return lines


def _evidence_line(evidence: GoalEvidence) -> str:
    return f"{evidence.source_type} {evidence.source_id} — {evidence.summary}"


def _waiting_on_artifact_lines(goal: GoalRunData) -> list[str]:
    if goal.status != "waiting":
        return []
    value = goal.extra_metadata.get("waiting_on_artifact")
    if not isinstance(value, dict):
        return []
    artifact_id = value.get("artifact_id")
    artifact_type = value.get("artifact_type")
    summary = value.get("summary")
    if not _is_exact_string(artifact_id) or not _is_exact_string(artifact_type) or not _is_exact_string(summary):
        return []
    return [f"Waiting on artifact: {artifact_type} {artifact_id} — {summary}"]


def _active_wait_lines(continuations: Sequence[GoalContinuationData]) -> list[str]:
    active = [continuation for continuation in continuations if continuation.status == "active"]
    if not active:
        return []
    lines = ["Active waits:"]
    for continuation in sorted(active, key=lambda item: (item.created_at, item.id)):
        parts = [f"- {continuation.wait_kind or 'wait'}: {continuation.summary}"]
        parts.extend(_wait_timing_parts(continuation))
        lines.append(" ".join(parts))
    return lines


def _wait_timing_parts(continuation: GoalContinuationData) -> list[str]:
    timing = [
        f"{label} {value.isoformat()}"
        for label, value in (
            ("expected", continuation.expected_fire_at),
            ("health check", continuation.health_check_at),
        )
        if isinstance(value, datetime)
    ]
    return [f"({'; '.join(timing)})"] if timing else []


def _journal_lines(goal: GoalRunData) -> list[str]:
    journal = _metadata_string(goal, GOAL_JOURNAL_METADATA_KEY)
    if journal is None:
        return []
    return ["Journal:", journal]


def _metadata_string(goal: GoalRunData, key: str) -> str | None:
    value = goal.extra_metadata.get(key)
    return value if _is_exact_string(value) else None


def _is_exact_string(value: object) -> bool:
    return isinstance(value, str) and bool(value)


__all__ = [
    "GOAL_TRANSITION_BLOCK_NAME",
    "GoalTransitionEvent",
    "GoalTransitionState",
    "goal_state_digest",
    "render_goal_state",
    "render_goal_transition",
]
