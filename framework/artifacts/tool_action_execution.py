"""Shared execution authority and lifecycle for tool-backed artifact actions."""

from __future__ import annotations

from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from framework.artifacts.action_metadata import (
    ARTIFACT_REVIEW_APPROVAL_SOURCE,
)
from framework.artifacts.action_specs import ArtifactToolActionConfig
from framework.artifacts.json_contract import canonical_json_hash, json_values_equal
from framework.artifacts.specs import get_artifact_tool_action_config
from framework.artifacts.writer import ArtifactWriter
from framework.context.tool_context import get_auth_principal, get_knowledge_base_scope
from framework.database.base import ArtifactData, ConversationMarkerData
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext, ToolRuntimeContext
from framework.execution.tool_runtime import build_tool_runtime_context
from framework.memory_policy import MEMORY_TOOL_NAMES
from framework.models.events import USER_INTERACTION_EVENT_TYPES
from framework.models.executable import EventMetadata, EventType
from framework.security.redaction import redact_text
from framework.settings.run_preferences import load_run_memory_capabilities
from framework.tool_auth import require_tool_runtime_policy
from framework.tools.argument_locks import apply_locked_arguments, configured_locked_arguments
from framework.tools.registry import tool_registry
from framework.tools.tool import Tool
from framework.tools.tool_service import ToolService
from framework.utils.kwargs_utils import build_call_id

_MIN_LEASE_TIMEOUT_MARGIN_SECONDS = 60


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


async def execute_artifact_tool(
    *,
    artifact: ArtifactData,
    action_name: str,
    tool_name: str,
    arguments: dict[str, Any],
    tenant_id: str,
    user_id: str,
) -> Any:
    """Run a declared tool with artifact review as the explicit approval authority.

    This deliberately ignores per-agent assignment because the authenticated app
    owns the action. Tenant-global tool activation, tool auth, schema validation,
    client initialization, timeout, retry, and execution telemetry remain active.
    """
    config = get_artifact_tool_action_config(artifact.artifact_type, action_name)
    if config is None or tool_name not in config.tool_names:
        raise ArtifactToolActionConfigurationError(
            f"Tool {tool_name!r} is not declared for {artifact.artifact_type}.{action_name}"
        )

    try:
        persisted_tool = await ToolService.get_tool_by_name(tool_name)
    except Exception as exc:
        raise ArtifactToolPreparationError(f"Could not resolve tool {tool_name!r} for this tenant.") from exc
    if persisted_tool is None:
        raise ArtifactToolUnavailableError(f"Tool {tool_name!r} is not active for this tenant.")
    tool = tool_registry.get_tool(tool_name)
    if tool is None:
        raise ArtifactToolUnavailableError(f"Tool {tool_name!r} is not registered in this runtime.")

    try:
        require_tool_runtime_policy(
            tool_name=tool.name,
            auth=tool.auth,
            supports_async=tool.supports_async,
            blocking=True,
        )
    except (TypeError, ValueError) as exc:
        raise ArtifactToolPreparationError(redact_text(str(exc), max_chars=500)) from exc
    if config.lease_timeout_seconds <= float(tool.timeout) + _MIN_LEASE_TIMEOUT_MARGIN_SECONDS:
        raise ArtifactToolActionConfigurationError(
            f"{artifact.artifact_type}.{action_name} lease_timeout_seconds must exceed tool {tool_name!r} "
            f"timeout by more than {_MIN_LEASE_TIMEOUT_MARGIN_SECONDS} seconds."
        )
    call_id = build_call_id("artifact_tool")
    try:
        memory_capabilities = await load_run_memory_capabilities(user_id, get_auth_principal())
    except Exception as exc:
        raise ArtifactToolPreparationError("Could not load the user's memory setting.") from exc
    # With memory off the memory tools are hidden, here as in agent runs.
    if not memory_capabilities["memory_enabled"] and tool_name in MEMORY_TOOL_NAMES:
        raise ArtifactToolUnavailableError(f"Tool {tool_name!r} is unavailable while memory is off.")
    try:
        runtime = build_tool_runtime_context(
            call_id=call_id,
            root_call_id=call_id,
            conversation_id=artifact.conversation_id,
            message_id=f"artifact_action:{artifact.id}:{action_name}",
            tenant_id=tenant_id,
            user_id=user_id,
            request_context=RuntimeContext(
                **memory_capabilities,
                knowledge_base_scope=get_knowledge_base_scope(),
                interactive_client=False,
                automated=False,
                origin_type="artifact_action",
                tool_approval_policies={"never": [tool_name]},
            ),
            arguments_from_user=True,
        )
    except Exception as exc:
        raise ArtifactToolPreparationError("Could not build artifact tool execution context.") from exc
    try:
        locked_arguments = configured_locked_arguments(tool, persisted_tool.configuration)
        tool.validate_parameters(apply_locked_arguments(tool.name, arguments, locked_arguments, runtime=runtime))
    except ValueError as exc:
        raise ArtifactToolPreparationError(redact_text(str(exc), max_chars=500)) from exc
    except ToolError as exc:
        raise ArtifactToolInputValidationError(
            redact_text(str(exc), max_chars=500),
            error_type=exc.error_type or type(exc).__name__,
        ) from exc

    try:
        artifact = await renew_artifact_tool_action_lease(artifact, config=config)
    except ArtifactToolActionError:
        raise
    except Exception as exc:
        raise ArtifactToolPreparationError("Could not renew the artifact action lease.") from exc

    metadata = EventMetadata(
        icon=tool.icon,
        display_name=tool.label or tool.name,
        description=tool.description,
        content_type=tool.inferred_content_type,
        show_prompt_to_user=False,
        show_in_timeline=False,
        show_in_panel=False,
        source_type=tool.timeline_source,
        additional_data={
            "approval_source": ARTIFACT_REVIEW_APPROVAL_SOURCE,
            "artifact_id": artifact.id,
            "artifact_type": artifact.artifact_type,
            "artifact_action": action_name,
            "tool_name": tool_name,
        },
    )

    return await _run_artifact_tool(
        tool,
        tool_name=tool_name,
        arguments=arguments,
        locked_arguments=locked_arguments,
        runtime=runtime,
        metadata=metadata,
        call_id=call_id,
    )


async def _run_artifact_tool(
    tool: Tool,
    *,
    tool_name: str,
    arguments: dict[str, Any],
    locked_arguments: dict[str, Any],
    runtime: ToolRuntimeContext,
    metadata: EventMetadata,
    call_id: str,
) -> Any:
    """Drive one prepared tool run to its terminal event and return its result, or raise the tool's error."""
    try:
        async with aclosing(
            tool.run(
                input=arguments,
                locked_arguments=locked_arguments,
                stream=False,
                runtime=runtime,
                metadata=metadata,
                approval_config_override=None,
            )
        ) as events:
            async for event in events:
                if event.type in USER_INTERACTION_EVENT_TYPES:
                    raise ArtifactToolExecutionError(
                        f"Artifact-reviewed tool {tool_name!r} attempted to start another approval interaction.",
                        error_type="UNEXPECTED_USER_INTERACTION",
                    )
                if event.call_id != call_id:
                    continue
                if event.type == EventType.ERROR:
                    raise _artifact_tool_error_event(event.content)
                if event.type == EventType.END:
                    if not isinstance(event.content, dict) or "result" not in event.content:
                        raise ArtifactToolExecutionError(
                            "Tool execution ended without a result.",
                            error_type="INVALID_RESULT",
                        )
                    return event.content["result"]
    except ArtifactToolActionError:
        raise
    except Exception as exc:
        message = str(exc)
        if not message or message.strip() != message:
            raise ArtifactToolExecutionError(
                "Tool execution raised an invalid exception contract.",
                error_type="INVALID_RESULT",
            ) from exc
        raise ArtifactToolExecutionError(
            redact_text(message, max_chars=500),
            error_type=type(exc).__name__,
        ) from exc

    raise ArtifactToolExecutionError("Tool execution ended without a terminal event.", error_type="INVALID_RESULT")


def _artifact_tool_error_event(content: Any) -> ArtifactToolExecutionError:
    """The execution error an ERROR event reports, or an INVALID_RESULT error when the event breaks its contract."""
    if not isinstance(content, dict):
        return ArtifactToolExecutionError(
            "Tool execution returned a non-object error event.",
            error_type="INVALID_RESULT",
        )
    message = content.get("error_message")
    error_type = content.get("error_type")
    if (
        not isinstance(message, str)
        or not message
        or message.strip() != message
        or not isinstance(error_type, str)
        or not error_type
        or error_type.strip() != error_type
    ):
        return ArtifactToolExecutionError(
            "Tool execution returned an invalid error event contract.",
            error_type="INVALID_RESULT",
        )
    return ArtifactToolExecutionError(redact_text(message, max_chars=500), error_type=error_type)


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
    "execute_artifact_tool",
    "mark_artifact_tool_action_outcome_unknown",
    "release_artifact_tool_action_claim",
    "renew_artifact_tool_action_lease",
]
