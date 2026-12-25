"""Shared HTTP contracts and lifecycle helpers for tool-backed artifact actions.

Extensions reach these through ``app.extension_artifacts``; their names and signatures are part of the public extension
API snapshot (verification/extension_api_v1.json, rulebook LAYER-3).
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any, Literal

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.endpoints.artifact_action_helpers import (
    RequireArtifact,
    queue_goal_progress_for_artifact_state_actions,
)
from agentflow_core.app.endpoints.artifact_response import ArtifactResponse, artifact_to_response
from agentflow_core.artifacts.action_specs import ArtifactToolActionConfig
from agentflow_core.artifacts.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL
from agentflow_core.artifacts.json_contract import json_values_equal
from agentflow_core.artifacts.specs import (
    ArtifactContentValidationError,
    artifact_tool_action_configs_for_type,
    get_artifact_tool_action_config,
    normalize_artifact_content,
)
from agentflow_core.artifacts.tool_action_execution import (
    ArtifactToolActionConfigurationError,
    ArtifactToolActionConflictError,
    ArtifactToolActionContentChangedError,
    ArtifactToolActionError,
    ArtifactToolActionOutcomeUnknownError,
    ArtifactToolExecutionError,
    ArtifactToolInputValidationError,
    ArtifactToolPreparationError,
    ArtifactToolUnavailableError,
    discard_artifact_tool_action,
    mark_artifact_tool_action_outcome_unknown,
    release_artifact_tool_action_claim,
)
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.errors import DatabaseError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.artifact_actions import execute_artifact_tool
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import is_exact_str

logger = get_logger()


class ArtifactReviewDiscardRequest(BaseModel):
    """Discard one exact reviewed snapshot for a declared tool-backed action."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    expected_content: dict[str, Any]


class ArtifactReviewDiscardResponse(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    success: Literal[True]
    artifact_id: str
    discarded: bool
    already_discarded: bool = False
    artifact: ArtifactResponse
    resolved_review_marker_id: str | None = None


def require_artifact_tool_action_config(artifact_type: str, action_name: str) -> ArtifactToolActionConfig:
    config = get_artifact_tool_action_config(artifact_type, action_name)
    if config is None:
        raise ApiError(
            400, ErrorCode.ARTIFACT_TOOL_ACTION_REQUIRED, f"{artifact_type}.{action_name} is not a tool-backed action"
        )
    return config


def require_discardable_artifact_tool_action_config(artifact_type: str) -> ArtifactToolActionConfig:
    """Return the unique tool action that owns reviewed discard for an artifact type."""
    matches = [
        config for config in artifact_tool_action_configs_for_type(artifact_type) if config.discarded_state is not None
    ]
    if not matches:
        raise ApiError(
            400, ErrorCode.ARTIFACT_DISCARD_UNSUPPORTED, f"{artifact_type} does not support reviewed discard"
        )
    if len(matches) > 1:
        raise ApiError(500, ErrorCode.ARTIFACT_DISCARD_AMBIGUOUS, "Artifact discard configuration is ambiguous.")
    return matches[0]


async def require_writable_artifact(
    *,
    artifact_id: str,
    current_user: AuthenticatedPrincipal,
    require_artifact: RequireArtifact,
    artifact_type: str | None = None,
) -> ArtifactData:
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    if artifact_type is not None and artifact.artifact_type != artifact_type:
        raise ApiError(
            400, ErrorCode.ARTIFACT_TYPE_MISMATCH, f"Artifact {artifact_id} is not a {artifact_type} artifact"
        )
    return artifact


def to_artifact_action_http_error(exc: Exception) -> HTTPException:
    if isinstance(
        exc,
        (
            ArtifactToolActionContentChangedError,
            ArtifactToolActionOutcomeUnknownError,
            ArtifactToolActionConflictError,
            ArtifactToolUnavailableError,
        ),
    ):
        return ApiError(409, ErrorCode.ARTIFACT_ACTION_CONFLICT, str(exc))
    if isinstance(exc, ArtifactToolInputValidationError):
        return ApiError(400, ErrorCode.ARTIFACT_ACTION_INPUT_INVALID, redact_text(str(exc), max_chars=500))
    if isinstance(exc, ArtifactToolPreparationError):
        return ApiError(503, ErrorCode.ARTIFACT_ACTION_UNAVAILABLE, "Artifact action is temporarily unavailable.")
    if isinstance(exc, ArtifactToolActionConfigurationError):
        return ApiError(500, ErrorCode.ARTIFACT_ACTION_MISCONFIGURED, "Artifact action configuration is invalid.")
    if isinstance(exc, ArtifactToolExecutionError):
        return ApiError(502, ErrorCode.ARTIFACT_TOOL_FAILED, redact_text(str(exc), max_chars=500))
    if isinstance(exc, ArtifactToolActionError):
        return ApiError(500, ErrorCode.ARTIFACT_ACTION_FAILED, "Artifact action failed.")
    return ApiError(500, ErrorCode.ARTIFACT_ACTION_FAILED, "Artifact action failed.")


def require_exact_tool_result_string(value: Any, *, field_name: str) -> str:
    """Return one required exact string from a tool result."""
    if not is_exact_str(value):
        raise ArtifactToolExecutionError(
            f"Tool result is missing {field_name}.",
            error_type="INVALID_RESULT",
        )
    return value


def optional_exact_tool_result_string(value: Any, *, field_name: str) -> str | None:
    """Return one optional exact string from a tool result."""
    if value is None:
        return None
    return require_exact_tool_result_string(value, field_name=field_name)


async def try_release_artifact_tool_action_claim(
    artifact_id: str,
    config: ArtifactToolActionConfig,
    expected_content: JsonObject,
) -> None:
    try:
        await release_artifact_tool_action_claim(
            artifact_id,
            config=config,
            expected_content=expected_content,
        )
    except (RuntimeError, OSError, DatabaseError):
        logger.warning(
            f"Failed to release artifact action claim artifact_id={artifact_id}",
            event="artifact.action.claim_release_failed",
            exc_info=True,
        )


async def try_mark_artifact_tool_action_outcome_unknown(
    artifact_id: str,
    config: ArtifactToolActionConfig,
    tool_name: str,
    expected_content: JsonObject,
    *,
    result_state: JsonObject | None = None,
) -> None:
    try:
        await mark_artifact_tool_action_outcome_unknown(
            artifact_id,
            config=config,
            tool_name=tool_name,
            expected_content=expected_content,
            result_state=result_state,
        )
    except (RuntimeError, OSError, DatabaseError):
        logger.warning(
            f"Failed to mark artifact action outcome unknown artifact_id={artifact_id}",
            event="artifact.action.mark_outcome_unknown_failed",
            exc_info=True,
        )


async def execute_artifact_tool_mutation(
    *,
    artifact: ArtifactData,
    config: ArtifactToolActionConfig,
    tool_name: str,
    arguments: JsonObject,
    tenant_id: str,
    user_id: str,
    pre_mutation_error_types: frozenset[str] = frozenset(),
) -> Any:
    """Execute one artifact tool mutation and persist its outcome classification."""
    try:
        return await execute_artifact_tool(
            artifact=artifact,
            action_name=config.action_name,
            tool_name=tool_name,
            arguments=arguments,
            tenant_id=tenant_id,
            user_id=user_id,
        )
    except (
        ArtifactToolActionConfigurationError,
        ArtifactToolUnavailableError,
        ArtifactToolInputValidationError,
        ArtifactToolPreparationError,
    ) as exc:
        await try_release_artifact_tool_action_claim(artifact.id, config, artifact.content)
        raise to_artifact_action_http_error(exc) from exc
    except ArtifactToolActionConflictError as exc:
        raise to_artifact_action_http_error(exc) from exc
    except ArtifactToolExecutionError as exc:
        if exc.error_type in pre_mutation_error_types:
            await try_release_artifact_tool_action_claim(artifact.id, config, artifact.content)
            validation_error = ArtifactToolInputValidationError(str(exc), error_type=exc.error_type)
            raise to_artifact_action_http_error(validation_error) from exc
        await try_mark_artifact_tool_action_outcome_unknown(artifact.id, config, tool_name, artifact.content)
        raise to_artifact_action_http_error(exc) from exc
    except ArtifactToolActionError as exc:
        await try_mark_artifact_tool_action_outcome_unknown(artifact.id, config, tool_name, artifact.content)
        raise to_artifact_action_http_error(exc) from exc
    except asyncio.CancelledError:
        cleanup = asyncio.create_task(
            try_mark_artifact_tool_action_outcome_unknown(
                artifact.id,
                config,
                tool_name,
                artifact.content,
            )
        )
        with suppress(asyncio.CancelledError):
            await asyncio.shield(cleanup)
        raise
    except Exception as exc:
        await try_mark_artifact_tool_action_outcome_unknown(artifact.id, config, tool_name, artifact.content)
        raise to_artifact_action_http_error(exc) from exc


async def discard_reviewed_artifact(
    *,
    artifact_id: str,
    body: ArtifactReviewDiscardRequest,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> ArtifactReviewDiscardResponse:
    artifact = await require_writable_artifact(
        artifact_id=artifact_id,
        current_user=current_user,
        require_artifact=require_artifact,
    )
    config = require_discardable_artifact_tool_action_config(artifact.artifact_type)
    try:
        expected_content = normalize_artifact_content(
            artifact.artifact_type,
            body.expected_content,
            previous=artifact.content if isinstance(artifact.content, dict) else None,
        )
    except ArtifactContentValidationError as exc:
        error_detail = {"message": str(exc), "errors": exc.errors}
        raise ApiError(
            400,
            ErrorCode.ARTIFACT_CONTENT_INVALID,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc
    try:
        content_is_canonical = json_values_equal(expected_content, body.expected_content)
    except (TypeError, ValueError) as exc:
        raise ApiError(
            400, ErrorCode.ARTIFACT_EXPECTED_JSON_INVALID, "expectedContent must contain valid JSON values."
        ) from exc
    if not content_is_canonical:
        raise ApiError(
            400,
            ErrorCode.ARTIFACT_EXPECTED_SHAPE_INVALID,
            "expectedContent must use the artifact's canonical JSON shape.",
        )

    already_discarded = bool(
        config.discarded_state is not None
        and isinstance(artifact.state, dict)
        and artifact.state.get(config.discarded_state) is True
    )
    try:
        completion = await discard_artifact_tool_action(
            artifact,
            config=config,
            expected_content=expected_content,
        )
    except Exception as exc:
        raise to_artifact_action_http_error(exc) from exc
    await queue_goal_progress_for_artifact_state_actions(
        conversation_id=completion.artifact.conversation_id,
        action_events=completion.action_events,
        current_user=current_user,
        credentials=credentials,
        source="discard_reviewed_artifact",
    )
    return ArtifactReviewDiscardResponse(
        success=True,
        artifact_id=artifact_id,
        discarded=True,
        already_discarded=already_discarded,
        artifact=await artifact_to_response(completion.artifact),
        resolved_review_marker_id=completion.resolved_review_marker_id,
    )


__all__ = [
    "ArtifactReviewDiscardRequest",
    "ArtifactReviewDiscardResponse",
    "discard_reviewed_artifact",
    "execute_artifact_tool_mutation",
    "optional_exact_tool_result_string",
    "require_artifact_tool_action_config",
    "require_discardable_artifact_tool_action_config",
    "require_exact_tool_result_string",
    "require_writable_artifact",
    "to_artifact_action_http_error",
    "try_mark_artifact_tool_action_outcome_unknown",
    "try_release_artifact_tool_action_claim",
]
