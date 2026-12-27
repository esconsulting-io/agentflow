"""Supported HTTP contracts for trusted extension artifact actions."""

from agentflow_core.app.endpoints.artifact_action_helpers import (
    RequireArtifact,
    require_artifact,
)
from agentflow_core.app.endpoints.artifact_response import (
    ArtifactResponse,
    artifact_to_response,
)
from agentflow_core.app.endpoints.artifact_tool_actions import (
    ArtifactReviewDiscardResponse,
    discard_reviewed_artifact,
    execute_artifact_tool_mutation,
    optional_exact_tool_result_string,
    require_artifact_tool_action_config,
    require_discardable_artifact_tool_action_config,
    require_exact_tool_result_string,
    require_writable_artifact,
    to_artifact_action_http_error,
    try_mark_artifact_tool_action_outcome_unknown,
    try_release_artifact_tool_action_claim,
)

__all__ = [
    "ArtifactResponse",
    "ArtifactReviewDiscardResponse",
    "RequireArtifact",
    "artifact_to_response",
    "discard_reviewed_artifact",
    "execute_artifact_tool_mutation",
    "optional_exact_tool_result_string",
    "require_artifact",
    "require_artifact_tool_action_config",
    "require_discardable_artifact_tool_action_config",
    "require_exact_tool_result_string",
    "require_writable_artifact",
    "to_artifact_action_http_error",
    "try_mark_artifact_tool_action_outcome_unknown",
    "try_release_artifact_tool_action_claim",
]
