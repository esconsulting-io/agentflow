"""Shared execution authority and lifecycle for tool-backed artifact actions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from agentflow_core.artifacts.action_metadata import (
    ARTIFACT_REVIEW_APPROVAL_SOURCE,
)
from agentflow_core.artifacts.action_specs import ArtifactToolActionConfig
from agentflow_core.artifacts.json_contract import canonical_json_hash, json_values_equal
from agentflow_core.artifacts.writer import ArtifactWriter
from agentflow_core.database.base import ArtifactData, ConversationMarkerData


class ArtifactToolActionError(RuntimeError):
    """Base error for declared artifact-action execution failures."""


class ArtifactToolActionConfigurationError(ArtifactToolActionError):
    """Raised when an artifact action attempts to use an undeclared tool."""


class ArtifactToolUnavailableError(ArtifactToolActionError):
    """Raised when a declared tool is not active for the tenant."""


class ArtifactToolPreparationError(ArtifactToolActionError):
    """Raised when infrastructure fails before a tool callable can begin."""


class ArtifactToolExecutionError(ArtifactToolActionError):
    """Raised when the tool runtime emits a terminal execution error."""

    def __init__(self, message: str, *, error_type: str | None = None) -> None:
        self.error_type = error_type
        super().__init__(message)


class ArtifactToolInputValidationError(ArtifactToolExecutionError):
    """Raised before a tool callable begins when its arguments are invalid."""


class ArtifactToolActionContentChangedError(ArtifactToolActionError):
    """Raised when the persisted artifact no longer matches the reviewed content."""


class ArtifactToolActionConflictError(ArtifactToolActionError):
    """Raised when another mutually exclusive artifact action already won."""


class ArtifactToolActionOutcomeUnknownError(ArtifactToolActionError):
    """Raised when retrying could duplicate a write whose outcome is unknown."""


@dataclass(frozen=True, slots=True)
class ArtifactToolActionClaim:
    artifact: ArtifactData
    already_completed: bool


@dataclass(frozen=True, slots=True)
class ArtifactToolActionCompletion:
    artifact: ArtifactData
    action_events: tuple[dict[str, Any], ...]
    resolved_review_marker_id: str | None = None


def _lease_is_stale(timestamp: Any, *, field_name: str, lease_timeout_seconds: int) -> bool:
    """Whether an in-progress claim outlived its lease.

    Only this module writes the lease timestamp, always as a timezone-aware ISO 8601 string, so any other value
    is corrupt state and raises instead of being read as an expired lease.
    """
    if not isinstance(timestamp, str):
        raise ArtifactToolActionError(f"Artifact action lease {field_name} is not an ISO 8601 timestamp.")
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError as exc:
        raise ArtifactToolActionError(f"Artifact action lease {field_name} is not an ISO 8601 timestamp.") from exc
    if parsed.utcoffset() is None:
        raise ArtifactToolActionError(f"Artifact action lease {field_name} has no timezone.")
    return (datetime.now(timezone.utc) - parsed).total_seconds() >= lease_timeout_seconds


def _expected_action_lifecycle_state(
    state: dict[str, Any],
    config: ArtifactToolActionConfig,
) -> dict[str, Any]:
    expected = {
        config.completed_state: state.get(config.completed_state),
        config.in_progress_state: state.get(config.in_progress_state),
        config.in_progress_at_state: state.get(config.in_progress_at_state),
        config.outcome_unknown_state: state.get(config.outcome_unknown_state),
    }
    if config.discarded_state is not None:
        expected[config.discarded_state] = state.get(config.discarded_state)
    return expected


def _raise_for_terminal_action_state(state: dict[str, Any], config: ArtifactToolActionConfig) -> None:
    if config.discarded_state is not None and state.get(config.discarded_state) is True:
        raise ArtifactToolActionConflictError("This reviewed artifact was already discarded.")
    if state.get(config.outcome_unknown_state) is True:
        raise ArtifactToolActionOutcomeUnknownError(
            "The previous action outcome could not be confirmed. Verify the external system before retrying."
        )


def _claimed_action_lifecycle_state(config: ArtifactToolActionConfig) -> dict[str, Any]:
    state: dict[str, Any] = {
        config.completed_state: None,
        config.completed_at_state: None,
        config.in_progress_state: True,
        config.failed_at_state: None,
        config.outcome_unknown_state: None,
        config.outcome_unknown_at_state: None,
        config.content_hash_state: None,
        config.tool_name_state: None,
        config.approval_source_state: None,
    }
    if config.discarded_state is not None:
        state[config.discarded_state] = None
    if config.discarded_at_state is not None:
        state[config.discarded_at_state] = None
    return state


def _claimed_expected_state(config: ArtifactToolActionConfig) -> dict[str, Any]:
    """The lifecycle state a live claim holds: in progress, not completed, discarded or of unknown outcome."""
    expected_state: dict[str, Any] = {
        config.completed_state: None,
        config.in_progress_state: True,
        config.outcome_unknown_state: None,
    }
    if config.discarded_state is not None:
        expected_state[config.discarded_state] = None
    return expected_state


def _validate_result_state(config: ArtifactToolActionConfig, result_state: dict[str, Any]) -> None:
    reserved_keys = sorted(config.managed_state_keys.intersection(result_state))
    if reserved_keys:
        raise ArtifactToolActionConfigurationError(
            "Artifact action result_state cannot overwrite framework-managed keys: " + ", ".join(reserved_keys)
        )


def _recorded_completion(
    artifact: ArtifactData,
    action_events: list[dict[str, Any]],
    review_marker: ConversationMarkerData | None,
) -> ArtifactToolActionCompletion:
    return ArtifactToolActionCompletion(
        artifact=artifact,
        action_events=tuple(action_events),
        resolved_review_marker_id=(
            review_marker.id if review_marker is not None and review_marker.state == "resolved" else None
        ),
    )


async def claim_artifact_tool_action(
    artifact: ArtifactData,
    *,
    config: ArtifactToolActionConfig,
    expected_content: dict[str, Any],
) -> ArtifactToolActionClaim:
    """Atomically claim an exact reviewed snapshot for one tool-backed action."""
    if not json_values_equal(artifact.content, expected_content):
        raise ArtifactToolActionContentChangedError("The artifact changed. Review the latest version before acting.")
    state = artifact.state
    if state.get(config.completed_state) is True:
        return ArtifactToolActionClaim(artifact=artifact, already_completed=True)
    _raise_for_terminal_action_state(state, config)

    expected_state = _expected_action_lifecycle_state(state, config)
    if state.get(config.in_progress_state) is True:
        if not _lease_is_stale(
            state.get(config.in_progress_at_state),
            field_name=config.in_progress_at_state,
            lease_timeout_seconds=config.lease_timeout_seconds,
        ):
            raise ArtifactToolActionConflictError("This artifact action is already in progress.")
        stale_artifact, _previous, updated = await ArtifactWriter.update_artifact_state_if_matches(
            artifact.id,
            {
                config.in_progress_state: False,
                config.outcome_unknown_state: True,
                config.outcome_unknown_at_state: datetime.now(timezone.utc).isoformat(),
            },
            expected_state,
            expected_content=expected_content,
        )
        if stale_artifact is None:
            raise ArtifactToolActionError(f"Artifact {artifact.id} not found")
        if updated:
            raise ArtifactToolActionOutcomeUnknownError(
                "The previous action stopped without a confirmed result. Verify the external system before retrying."
            )
        if not json_values_equal(stale_artifact.content, expected_content):
            raise ArtifactToolActionContentChangedError(
                "The artifact changed. Review the latest version before acting."
            )
        latest_state = stale_artifact.state
        if latest_state.get(config.completed_state) is True:
            return ArtifactToolActionClaim(artifact=stale_artifact, already_completed=True)
        _raise_for_terminal_action_state(latest_state, config)
        raise ArtifactToolActionConflictError("The artifact action lease changed while its stale claim was resolved.")

    claimed_artifact, _previous, claimed = await ArtifactWriter.update_artifact_state_if_matches(
        artifact.id,
        {
            **_claimed_action_lifecycle_state(config),
            config.in_progress_at_state: datetime.now(timezone.utc).isoformat(),
        },
        expected_state,
        expected_content=expected_content,
    )
    if claimed_artifact is None:
        raise ArtifactToolActionError(f"Artifact {artifact.id} not found")
    if claimed:
        return ArtifactToolActionClaim(artifact=claimed_artifact, already_completed=False)
    if not json_values_equal(claimed_artifact.content, expected_content):
        raise ArtifactToolActionContentChangedError("The artifact changed. Review the latest version before acting.")

    latest_state = claimed_artifact.state
    if latest_state.get(config.completed_state) is True:
        return ArtifactToolActionClaim(artifact=claimed_artifact, already_completed=True)
    _raise_for_terminal_action_state(latest_state, config)
    raise ArtifactToolActionConflictError("This artifact action is already in progress.")


async def release_artifact_tool_action_claim(
    artifact_id: str,
    *,
    config: ArtifactToolActionConfig,
    expected_content: dict[str, Any],
) -> None:
    """Release a claim after a failure known to precede the tool callable."""
    updated, _previous, matched = await ArtifactWriter.update_artifact_state_if_matches(
        artifact_id,
        {
            config.in_progress_state: False,
            config.failed_at_state: datetime.now(timezone.utc).isoformat(),
        },
        {
            config.completed_state: None,
            config.in_progress_state: True,
            config.outcome_unknown_state: None,
        },
        expected_content=expected_content,
    )
    if updated is None:
        raise ArtifactToolActionError(f"Artifact {artifact_id} not found")
    if not matched:
        raise ArtifactToolActionConflictError("The artifact lifecycle changed before its claim could be released.")


async def renew_artifact_tool_action_lease(
    artifact: ArtifactData,
    *,
    config: ArtifactToolActionConfig,
) -> ArtifactData:
    """Renew the durable lease immediately before one declared tool invocation."""
    expected_state = _claimed_expected_state(config)
    updated, _previous, matched = await ArtifactWriter.update_artifact_state_if_matches(
        artifact.id,
        {config.in_progress_at_state: datetime.now(timezone.utc).isoformat()},
        expected_state,
        expected_content=artifact.content,
    )
    if updated is None:
        raise ArtifactToolActionError(f"Artifact {artifact.id} not found")
    if not matched:
        raise ArtifactToolActionConflictError("The artifact lifecycle changed before its tool could start.")
    return updated


async def mark_artifact_tool_action_outcome_unknown(
    artifact_id: str,
    *,
    config: ArtifactToolActionConfig,
    tool_name: str,
    expected_content: dict[str, Any],
    result_state: dict[str, Any] | None = None,
) -> ArtifactData:
    """Freeze retries when a mutation may have committed without a confirmed response."""
    if result_state is None:
        result_state = {}
    _validate_result_state(config, result_state)
    expected_state = _claimed_expected_state(config)
    updated, _previous, matched = await ArtifactWriter.update_artifact_state_if_matches(
        artifact_id,
        {
            config.in_progress_state: False,
            config.outcome_unknown_state: True,
            config.outcome_unknown_at_state: datetime.now(timezone.utc).isoformat(),
            config.tool_name_state: tool_name,
            config.approval_source_state: ARTIFACT_REVIEW_APPROVAL_SOURCE,
            **result_state,
        },
        expected_state,
        expected_content=expected_content,
    )
    if updated is None:
        raise ArtifactToolActionError(f"Artifact {artifact_id} not found")
    if matched:
        return updated
    latest_state = updated.state
    if latest_state.get(config.completed_state) is True or latest_state.get(config.outcome_unknown_state) is True:
        return updated
    raise ArtifactToolActionConflictError(
        "The artifact lifecycle changed before its unknown outcome could be recorded."
    )


async def complete_artifact_tool_action(
    artifact_id: str,
    *,
    config: ArtifactToolActionConfig,
    expected_content: dict[str, Any],
    tool_name: str,
    result_state: dict[str, Any],
) -> ArtifactToolActionCompletion:
    """Persist the terminal action state only for the exact claimed snapshot."""
    _validate_result_state(config, result_state)
    state = {
        config.completed_state: True,
        config.completed_at_state: datetime.now(timezone.utc).isoformat(),
        config.in_progress_state: False,
        config.content_hash_state: canonical_json_hash(expected_content),
        config.tool_name_state: tool_name,
        config.approval_source_state: ARTIFACT_REVIEW_APPROVAL_SOURCE,
        **result_state,
    }
    expected_state = _claimed_expected_state(config)
    (
        updated,
        _previous,
        matched,
        action_events,
        review_marker,
    ) = await ArtifactWriter.update_artifact_state_and_record_action_events_if_matches_with_events(
        artifact_id,
        state,
        expected_state,
        expected_content=expected_content,
    )
    if updated is None:
        raise ArtifactToolActionError(f"Artifact {artifact_id} not found")
    if not matched:
        raise ArtifactToolActionConflictError("The artifact lifecycle changed before completion could be recorded.")
    return _recorded_completion(updated, action_events, review_marker)


async def discard_artifact_tool_action(
    artifact: ArtifactData,
    *,
    config: ArtifactToolActionConfig,
    expected_content: dict[str, Any],
) -> ArtifactToolActionCompletion:
    """Atomically discard an unexecuted reviewed snapshot."""
    if config.discarded_state is None or config.discarded_at_state is None:
        raise ArtifactToolActionConfigurationError(
            f"{config.artifact_type}.{config.action_name} does not declare a discard lifecycle."
        )
    if not json_values_equal(artifact.content, expected_content):
        raise ArtifactToolActionContentChangedError(
            "The artifact changed. Review the latest version before discarding."
        )
    state = artifact.state
    if state.get(config.discarded_state) is True:
        return ArtifactToolActionCompletion(artifact=artifact, action_events=())
    if state.get(config.completed_state) is True:
        raise ArtifactToolActionConflictError("This reviewed artifact was already completed.")
    if state.get(config.in_progress_state) is True:
        raise ArtifactToolActionConflictError("This artifact action is already in progress.")
    if state.get(config.outcome_unknown_state) is True:
        raise ArtifactToolActionOutcomeUnknownError(
            "The previous action outcome is unknown, so this artifact cannot be discarded yet."
        )

    (
        updated,
        _previous,
        matched,
        action_events,
        review_marker,
    ) = await ArtifactWriter.update_artifact_state_and_record_action_events_if_matches_with_events(
        artifact.id,
        {
            config.discarded_state: True,
            config.discarded_at_state: datetime.now(timezone.utc).isoformat(),
        },
        _expected_action_lifecycle_state(state, config),
        expected_content=expected_content,
    )
    if updated is None:
        raise ArtifactToolActionError(f"Artifact {artifact.id} not found")
    if matched:
        return _recorded_completion(updated, action_events, review_marker)
    if not json_values_equal(updated.content, expected_content):
        raise ArtifactToolActionContentChangedError(
            "The artifact changed. Review the latest version before discarding."
        )
    raise ArtifactToolActionConflictError("The artifact lifecycle changed before it could be discarded.")


__all__ = [
    "ArtifactToolActionClaim",
    "ArtifactToolActionCompletion",
    "ArtifactToolActionConfigurationError",
    "ArtifactToolActionConflictError",
    "ArtifactToolActionContentChangedError",
    "ArtifactToolActionError",
    "ArtifactToolActionOutcomeUnknownError",
    "ArtifactToolExecutionError",
    "ArtifactToolInputValidationError",
    "ArtifactToolPreparationError",
    "ArtifactToolUnavailableError",
    "claim_artifact_tool_action",
    "complete_artifact_tool_action",
    "discard_artifact_tool_action",
    "mark_artifact_tool_action_outcome_unknown",
    "release_artifact_tool_action_claim",
    "renew_artifact_tool_action_lease",
]
