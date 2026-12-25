"""Read exact saved artifact content and its whole-content hash in one call."""

from __future__ import annotations

from typing import Annotated, Any

from jsonpointer import JsonPointer, JsonPointerException
from pydantic import Field

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.content_edits import ContentPath, editable_artifact_content
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.artifacts.markers import ARTIFACT_ID_PATTERN
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.exceptions import ToolError
from agentflow_core.runtime_resources.view_controls import artifact_view_targets, view_capabilities

ArtifactId = Annotated[str, Field(min_length=5, max_length=132, pattern=ARTIFACT_ID_PATTERN.pattern)]


@tool(
    parallel_safe=True,
    label="Read Artifact",
    side_effects="none",
    description=(
        "Read the saved content of an artifact in the current conversation, with its whole-content content_hash. "
        "Pass that content_hash to update_artifact as expected_content_hash; never invent a hash. "
        "The root exposes editable content. Use a JSON pointer path to inspect a saved field, including "
        "read-only datasets (/dataset) or calculation results. The hash still covers the whole artifact. "
        "For view-only requests, view_components lists open components and their "
        "interact_artifact operations. Never reconstruct unseen content from a summary."
    ),
    tags=["artifact", "retrieval"],
    group="Agent Capabilities",
    icon="book",
    auth=None,
    supports_async=False,
    cache="never",
    show_in_timeline=False,
    evictable=True,
)
async def read_artifact(
    artifact_id: ArtifactId,
    path: ContentPath = "",
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Return the saved content, or one field of it, from an artifact in the calling conversation.

    Args:
        artifact_id: Exact saved artifact ID.
        path: JSON pointer within the saved content; empty reads the whole editable content.
    """
    if not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
        raise ToolError("Invalid artifact_id.", tool_name="read_artifact")
    conversation_id = runtime.conversation.conversation_id
    user_id = runtime.identity.user_id
    if not conversation_id or not user_id:
        raise ToolError(
            "read_artifact requires an authenticated conversation context.",
            tool_name="read_artifact",
            error_type="ArtifactReadForbidden",
        )
    db = await get_database()
    if not await ConversationGrantStore(db).verify_conversation_access(
        conversation_id, user_id, required_access_level="viewer"
    ):
        raise ToolError(
            "Artifact reading requires access to this conversation.",
            tool_name="read_artifact",
            error_type="ArtifactReadForbidden",
        )
    artifact = await ArtifactService.get_artifact(artifact_id)
    if artifact is None or artifact.conversation_id != conversation_id:
        raise ToolError(
            f"Artifact '{artifact_id}' not found in this conversation.",
            tool_name="read_artifact",
            error_type="ArtifactNotFound",
        )
    try:
        selected = JsonPointer(path).resolve(
            artifact.content if path else editable_artifact_content(artifact.artifact_type, artifact.content)
        )
    except JsonPointerException as exc:
        raise ToolError(
            "Content path does not exist.", tool_name="read_artifact", error_type="ArtifactPathNotFound"
        ) from exc
    result = {
        "artifact_id": artifact.id,
        "artifact_type": artifact.artifact_type,
        "content_hash": canonical_json_hash(artifact.content),
        "path": path,
        "content": selected,
    }
    if runtime.client.artifact_viewer_id:
        result.update(view_capabilities(await artifact_view_targets(artifact, runtime)))
    return result
