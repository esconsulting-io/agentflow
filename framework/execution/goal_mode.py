"""Backend-only parsing and prompt rendering for goal-mode turns."""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
import json
import re
from typing import Annotated, Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class MalformedGoalCommand(ValueError):
    """Raised when a goal command prefix is present but invalid."""


class InvalidGoalMetadata(ValueError):
    """Raised when persisted goal metadata has the current contract shape but invalid values."""


@dataclass(frozen=True)
class GoalCommand:
    """Normalized representation of a user-entered /goal command."""

    action: Literal["set", "clear", "complete"]
    objective: str
    model_message: str
    acceptance_criteria: tuple[str, ...] = ()


@dataclass(frozen=True)
class ActiveGoal:
    """Validated active goal state loaded from conversation metadata."""

    objective: str
    acceptance_criteria: tuple[str, ...] = ()
    progress: GoalProgress | None = None


@dataclass(frozen=True)
class GoalTelemetry:
    """Sanitized low-cardinality goal-mode telemetry fields."""

    active: bool
    action: Literal["set", "continue", "clear", "complete", "none"]
    status: Literal["active", "completed", "cleared", "none"]
    source: Literal["slash_command", "metadata", "none"]
    acceptance_criteria_count: int = 0
    objective_chars: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "goal_mode_active": self.active,
            "goal_mode_action": self.action,
            "goal_mode_status": self.status,
            "goal_mode_source": self.source,
            "goal_mode_acceptance_criteria_count": self.acceptance_criteria_count,
            "goal_mode_objective_chars": self.objective_chars,
        }


ACTIVE_GOAL_METADATA_KEY = "active_goal"
ACTIVE_GOAL_METADATA_VERSION = 1
GoalStateStatus = Literal["active", "completed", "cleared"]
GoalStateSource = Literal["slash_command"]
GoalProgressStatus = Literal["pending", "in_progress", "completed", "blocked"]
_ACCEPTANCE_CRITERIA_HEADING = "acceptance criteria"
_GOAL_OPERATING_LOOP_HEADINGS = {
    "<goal_operating_loop>",
    "use a focused agent loop",
    "use a focused agent loop:",
}
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*]\s+|\d+[.)]\s+)")
_SECTION_HEADING_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _/-]{0,80}:\s*$")


class GoalCriterionProgress(BaseModel):
    """Non-textual progress for one acceptance criterion."""

    model_config = ConfigDict(extra="forbid")

    criterion_index: Annotated[int, Field(strict=True, ge=1)]
    status: GoalProgressStatus


class GoalProgress(BaseModel):
    """Non-textual goal progress persisted inside active_goal metadata."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = ACTIVE_GOAL_METADATA_VERSION
    status: GoalProgressStatus = "pending"
    criteria: tuple[GoalCriterionProgress, ...] = ()
    completed_count: Annotated[int, Field(strict=True, ge=0)] = 0
    total_count: Annotated[int, Field(strict=True, ge=0)] = 0
    updated_at: str | None = None

    @field_validator("updated_at", mode="before")
    @classmethod
    def _normalize_updated_at(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("updated_at must be a string")
        normalized = value.strip()
        return normalized or None

    @model_validator(mode="after")
    def _validate_counts_and_indexes(self) -> GoalProgress:
        if self.completed_count > self.total_count:
            raise ValueError("completed_count cannot exceed total_count")
        if self.total_count > 0 and len(self.criteria) != self.total_count:
            raise ValueError("criteria progress must include one entry per acceptance criterion")
        seen_indexes: set[int] = set()
        completed_entries = 0
        for item in self.criteria:
            if item.criterion_index in seen_indexes:
                raise ValueError("criteria progress indexes must be unique")
            seen_indexes.add(item.criterion_index)
            if item.criterion_index > self.total_count:
                raise ValueError("criteria progress index cannot exceed total_count")
            if item.status == "completed":
                completed_entries += 1
        if completed_entries != self.completed_count:
            raise ValueError("completed_count must match completed criteria")
        return self


class GoalState(BaseModel):
    """Typed wrapper for the persisted goal metadata payload."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = ACTIVE_GOAL_METADATA_VERSION
    status: GoalStateStatus
    source: GoalStateSource = "slash_command"
    objective: str | None = None
    acceptance_criteria: tuple[str, ...] = ()
    progress: GoalProgress | None = None

    @field_validator("objective", mode="before")
    @classmethod
    def _normalize_objective(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("objective must be a string")
        normalized = value.strip()
        return normalized

    @field_validator("acceptance_criteria", mode="before")
    @classmethod
    def _normalize_acceptance_criteria(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        if not isinstance(value, (list, tuple)):
            raise ValueError("acceptance_criteria must be a list")
        criteria: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("acceptance_criteria entries must be strings")
            stripped = item.strip()
            if stripped:
                criteria.append(stripped)
        return tuple(criteria)

    @model_validator(mode="after")
    def _validate_active_goal(self) -> GoalState:
        if self.status == "active" and not self.objective:
            raise ValueError("active goal requires an objective")
        if self.progress is not None and self.progress.total_count != len(self.acceptance_criteria):
            raise ValueError("goal progress total_count must match acceptance criteria count")
        return self

    @classmethod
    def from_command(cls, command: GoalCommand) -> GoalState:
        """Build active state for a parsed `/goal <objective>` command."""
        if command.action != "set":
            raise ValueError(f"Cannot build active goal state for {command.action!r} command.")
        return cls(
            status="active",
            objective=command.objective,
            acceptance_criteria=command.acceptance_criteria,
        )

    @classmethod
    def inactive(
        cls,
        action: Literal["clear", "complete"],
        *,
        objective: str | None = None,
        acceptance_criteria: Sequence[str] = (),
        progress: GoalProgress | None = None,
    ) -> GoalState:
        """Build inactive lifecycle state while preserving completed goal context."""
        status: GoalStateStatus = "cleared" if action == "clear" else "completed"
        return cls(
            status=status,
            objective=objective if action == "complete" else None,
            acceptance_criteria=tuple(acceptance_criteria) if action == "complete" else (),
            progress=progress if action == "complete" else None,
        )

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> GoalState | None:
        """Validate a persisted active_goal payload.

        Unsupported historical payloads return ``None``. Current-contract
        payloads with malformed values raise so corrupted metadata is not
        silently treated as "no goal".
        """
        if payload.get("version") != ACTIVE_GOAL_METADATA_VERSION:
            return None
        if payload.get("source") != "slash_command":
            return None
        try:
            return cls.model_validate(payload)
        except ValidationError as exc:
            raise InvalidGoalMetadata("active_goal metadata is invalid") from exc

    @classmethod
    def from_metadata(cls, metadata: Mapping[str, Any] | None) -> GoalState | None:
        """Return validated goal state from a conversation metadata object."""
        if not metadata:
            return None
        payload = metadata.get(ACTIVE_GOAL_METADATA_KEY)
        if not isinstance(payload, Mapping):
            return None
        return cls.from_payload(payload)

    def to_payload(self) -> dict[str, Any]:
        """Render the existing persisted JSON shape without unset optional keys."""
        payload: dict[str, Any] = {
            "version": self.version,
            "status": self.status,
            "source": self.source,
        }
        if self.objective is not None:
            payload["objective"] = self.objective
        if self.acceptance_criteria:
            payload["acceptance_criteria"] = list(self.acceptance_criteria)
        if self.progress is not None:
            payload["progress"] = self.progress.model_dump(mode="json", exclude_none=True)
        return payload

    def to_metadata_delta(self) -> dict[str, dict[str, Any]]:
        """Render a top-level conversation metadata merge delta."""
        return {ACTIVE_GOAL_METADATA_KEY: self.to_payload()}

    def to_active_goal(self) -> ActiveGoal | None:
        """Return runtime active goal context when this state is active."""
        if self.status != "active" or not self.objective:
            return None
        return ActiveGoal(
            objective=self.objective,
            acceptance_criteria=self.acceptance_criteria,
            progress=self.progress,
        )


def parse_goal_command(message: str) -> GoalCommand | None:
    """Parse a leading `/goal <objective>` command.

    Only a command at the start of the message, after optional leading
    whitespace, is recognized. Inline mentions of `/goal` remain normal chat.
    """
    stripped_leading = message.lstrip()
    if not stripped_leading.startswith("/goal"):
        return None

    remainder = stripped_leading[len("/goal") :]
    if remainder and not remainder[0].isspace():
        return None

    command_text = remainder.strip()
    if not command_text:
        raise MalformedGoalCommand("Goal command requires a non-empty objective.")

    if command_text in {"clear", "complete"}:
        return GoalCommand(action=command_text, objective="", model_message="")

    objective, acceptance_criteria = _parse_goal_payload(command_text)
    if not objective:
        raise MalformedGoalCommand("Goal command requires a non-empty objective.")
    return GoalCommand(
        action="set",
        objective=objective,
        model_message=objective,
        acceptance_criteria=acceptance_criteria,
    )


def _parse_goal_payload(command_text: str) -> tuple[str, tuple[str, ...]]:
    lines = command_text.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)

    objective_end = len(lines)
    for index, line in enumerate(lines):
        stripped = line.strip()
        if _acceptance_heading_suffix(stripped) is not None:
            objective_end = index
            break
        if _is_goal_operating_loop_heading(stripped):
            objective_end = index
            break

    objective_lines = lines[:objective_end]
    while objective_lines and not objective_lines[-1].strip():
        objective_lines.pop()

    objective = "\n".join(line.strip() if line.strip() else "" for line in objective_lines).strip()
    return objective, _parse_acceptance_criteria(lines)


def _acceptance_heading_suffix(stripped_line: str) -> str | None:
    lowered = stripped_line.lower()
    if lowered == _ACCEPTANCE_CRITERIA_HEADING:
        return ""
    prefix = f"{_ACCEPTANCE_CRITERIA_HEADING}:"
    if lowered.startswith(prefix):
        return stripped_line[len(prefix) :].strip()
    return None


def _is_goal_operating_loop_heading(stripped_line: str) -> bool:
    return stripped_line.lower() in _GOAL_OPERATING_LOOP_HEADINGS


def _parse_acceptance_criteria(lines: Sequence[str]) -> tuple[str, ...]:
    criteria: list[str] = []
    collecting = False
    for line in lines:
        stripped = line.strip()
        heading_suffix = _acceptance_heading_suffix(stripped)
        if heading_suffix is not None:
            collecting = True
            if heading_suffix:
                criteria.append(_strip_list_marker(heading_suffix))
            continue
        if not collecting:
            continue
        if not stripped:
            continue
        if _SECTION_HEADING_RE.match(stripped):
            break
        criterion = _strip_list_marker(stripped)
        if criterion:
            criteria.append(criterion)
    return tuple(criteria)


def _strip_list_marker(line: str) -> str:
    return _LIST_MARKER_RE.sub("", line).strip()


def build_active_goal_metadata(command: GoalCommand) -> dict[str, dict[str, Any]]:
    """Build the conversation metadata delta for an accepted goal command."""
    return GoalState.from_command(command).to_metadata_delta()


def build_inactive_goal_metadata(
    action: Literal["clear", "complete"],
    *,
    objective: str | None = None,
    acceptance_criteria: Sequence[str] = (),
    progress: GoalProgress | None = None,
) -> dict[str, dict[str, Any]]:
    """Build the conversation metadata delta for a goal lifecycle command."""
    return GoalState.inactive(
        action,
        objective=objective,
        acceptance_criteria=acceptance_criteria,
        progress=progress,
    ).to_metadata_delta()


def active_goal_from_metadata(metadata: Mapping[str, Any] | None) -> ActiveGoal | None:
    """Return validated active goal state from conversation metadata."""
    state = GoalState.from_metadata(metadata)
    return state.to_active_goal() if state is not None else None


def goal_telemetry_from_state(
    active_goal: ActiveGoal | None,
    *,
    action: Literal["set", "continue", "none"],
    source: Literal["slash_command", "metadata", "none"],
) -> GoalTelemetry:
    """Build sanitized telemetry for a turn with optional active goal context."""
    if active_goal is None:
        return GoalTelemetry(active=False, action="none", status="none", source="none")
    objective = active_goal.objective.strip()
    return GoalTelemetry(
        active=True,
        action=action,
        status="active",
        source=source,
        acceptance_criteria_count=len(active_goal.acceptance_criteria),
        objective_chars=len(objective),
    )


def goal_lifecycle_telemetry(
    state: GoalState,
    *,
    action: Literal["clear", "complete"],
) -> GoalTelemetry:
    """Build sanitized telemetry for metadata-only lifecycle commands."""
    objective = state.objective or ""
    return GoalTelemetry(
        active=False,
        action=action,
        status=state.status,
        source="slash_command",
        acceptance_criteria_count=len(state.acceptance_criteria),
        objective_chars=len(objective),
    )


def _escaped_objective_json(objective: str) -> str:
    return escape(json.dumps(objective), quote=False)


def _acceptance_criteria_lines(acceptance_criteria: Sequence[str]) -> list[str]:
    criteria = [criterion.strip() for criterion in acceptance_criteria if criterion.strip()]
    if not criteria:
        return []
    return [
        "  acceptance_criteria:",
        *[f"    - {_escaped_objective_json(criterion)}" for criterion in criteria],
    ]


def _goal_progress_lines(progress: GoalProgress | None) -> list[str]:
    if progress is None:
        return []
    lines = [
        "  progress:",
        f"    status: {json.dumps(progress.status)}",
        f"    completed_count: {progress.completed_count}",
        f"    total_count: {progress.total_count}",
    ]
    if progress.updated_at:
        lines.append(f"    updated_at: {json.dumps(progress.updated_at)}")
    if progress.criteria:
        lines.append("    criteria:")
        for item in sorted(progress.criteria, key=lambda criterion: criterion.criterion_index):
            lines.extend(
                [
                    f"      - criterion_index: {item.criterion_index}",
                    f"        status: {json.dumps(item.status)}",
                ]
            )
    return lines


def render_active_goal_block(
    objective: str,
    acceptance_criteria: Sequence[str] = (),
    progress: GoalProgress | None = None,
) -> str:
    """Render escaped stable goal context for RuntimeContext prompt blocks."""
    escaped_objective = _escaped_objective_json(objective)
    return "\n".join(
        [
            "<active_goal>",
            f"  objective: {escaped_objective}",
            *_acceptance_criteria_lines(acceptance_criteria),
            *_goal_progress_lines(progress),
            "</active_goal>",
        ]
    )


def render_active_goal_turn_reminder(
    objective: str,
    acceptance_criteria: Sequence[str] = (),
    progress: GoalProgress | None = None,
) -> str:
    """Render escaped current-turn reminder context for replayable turn input."""
    escaped_objective = _escaped_objective_json(objective)
    return "\n".join(
        [
            "<active_goal_turn_reminder>",
            "  Keep this turn aligned with the active goal.",
            f"  objective: {escaped_objective}",
            *_acceptance_criteria_lines(acceptance_criteria),
            *_goal_progress_lines(progress),
            "</active_goal_turn_reminder>",
        ]
    )


def render_goal_operating_loop() -> str:
    """Render the stable working loop that accompanies active goal state."""
    return "\n".join(
        [
            "<goal_operating_loop>",
            "  Use a focused agent loop:",
            "  1. Read fresh disk, repo, and task state before editing.",
            "  2. Aim at one bounded outcome with acceptance criteria.",
            "  3. Loop on one concrete slice at a time.",
            "  4. Prove the result with focused validation.",
            "  5. Handoff with changed files, checks run, blockers, and next action.",
            "  If the goal is broad, keep advancing the next concrete slice instead of re-planning.",
            "</goal_operating_loop>",
        ]
    )


__all__ = [
    "ACTIVE_GOAL_METADATA_KEY",
    "ACTIVE_GOAL_METADATA_VERSION",
    "ActiveGoal",
    "GoalCommand",
    "GoalCriterionProgress",
    "GoalProgress",
    "GoalProgressStatus",
    "GoalState",
    "GoalStateSource",
    "GoalStateStatus",
    "GoalTelemetry",
    "InvalidGoalMetadata",
    "MalformedGoalCommand",
    "active_goal_from_metadata",
    "build_active_goal_metadata",
    "build_inactive_goal_metadata",
    "goal_lifecycle_telemetry",
    "goal_telemetry_from_state",
    "parse_goal_command",
    "render_active_goal_block",
    "render_goal_operating_loop",
    "render_active_goal_turn_reminder",
]
