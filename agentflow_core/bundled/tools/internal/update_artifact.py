"""Persist a targeted or complete authored-artifact revision with snapshot conflict detection."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Any

from pydantic import Field, JsonValue

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.artifacts import is_llm_authored_artifact_type
from agentflow_core.artifacts.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL, ArtifactService
from agentflow_core.artifacts.authored_content import AuthoredArtifactContent, AuthoredArtifactValidationError
from agentflow_core.artifacts.content_edits import (
    ArtifactContentPatch,
    apply_artifact_content_patch,
    editable_artifact_content,
    edited_artifact_content,
)
from agentflow_core.artifacts.defaults import artifact_read_only_content_keys
from agentflow_core.artifacts.generation_errors import artifact_content_error_message
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.artifacts.markers import ARTIFACT_ID_PATTERN
from agentflow_core.artifacts.progress import artifact_result_delta_payload
from agentflow_core.artifacts.specs import ArtifactContentValidationError, get_content_edit_action
from agentflow_core.artifacts.writer import ArtifactContentPermissionError
from agentflow_core.attachments import artifact_export  # noqa: F401  # Install draft file lookup and materialization.
from agentflow_core.database.base import ArtifactContentConflict
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.domain_errors import ToolDraftGenerationError
from agentflow_core.exceptions import ToolError
from agentflow_core.runtime_resources.artifacts import tool_artifact_spec
from agentflow_core.tools.draft import ToolDraftValidationUnavailableError


@tool(
    side_effects="once",
    conversation_local=True,
    label="Update Artifact",
    description=(
        "Edit an existing authored artifact in this conversation, preserving its ID and open panel. "
        "Pass the latest content_hash as expected_content_hash. Use read_artifact for missing or stale details. "
        "This is the only way to change a saved artifact; an artifact tag always creates a new one. "
        "Supply exactly one of patch or content. Prefer patch for focused edits: format=text uses operations "
        "with a JSON pointer path, unique old_text and new_text; format=json_patch uses RFC 6902 operations. "
        "Paths start at the content root (e.g. /title, not /content/title). All edits are validated together. "
        "Use content only for intentional complete rewrites after reading the whole artifact. "
        "Returns saved=true only after persistence succeeds and refreshes the open panel. "
        "If content changed since the read, read it again before retrying. "
        "Use this tool for edits; an artifact reference only presents existing content and cannot save changes."
    ),
    tags=["artifact", "editing"],
    group="Agent Capabilities",
    icon="description",
    auth=None,
    supports_async=False,
    cache="never",
)
async def update_artifact(
    artifact_id: Annotated[str, Field(min_length=5, max_length=132, pattern=ARTIFACT_ID_PATTERN.pattern)],
    expected_content_hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")],
    content: dict[str, JsonValue] | None = None,
    patch: ArtifactContentPatch | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncIterator[dict[str, Any]]:
    """Validate and conditionally save one candidate, then publish its saved snapshot.

    Args:
        artifact_id: Exact existing artifact ID in the current conversation.
        expected_content_hash: Exact whole-content hash from the latest create, read or update; never invent a hash.
        content: Complete replacement; mutually exclusive with patch.
        patch: Focused JSON or unique exact-text edits against the read content document.
    """
    if (content is None) == (patch is None):
        raise ToolError(
            "Supply exactly one of content or patch.", tool_name="update_artifact", error_type="ArtifactEditInvalid"
        )
    conversation_id = runtime.conversation.conversation_id
    message_id = runtime.conversation.message_id
    agent_id = runtime.identity.agent_id
    user_id = runtime.identity.user_id
    if not conversation_id or not message_id or not agent_id or not user_id:
        raise ToolError("update_artifact requires an agent conversation context.", tool_name="update_artifact")
    db = await get_database()
    if not await ConversationGrantStore(db).verify_conversation_access(
        conversation_id, user_id, required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL
    ):
        raise ToolError(
            "Artifact editing requires write access to this conversation.",
            tool_name="update_artifact",
            error_type="ArtifactWriteForbidden",
        )
    current = await ArtifactService.get_artifact(artifact_id)
    if current is None or current.conversation_id != conversation_id:
        raise ToolError(
            f"Artifact '{artifact_id}' not found in this conversation.",
            tool_name="update_artifact",
            error_type="ArtifactNotFound",
        )
    spec = await tool_artifact_spec(db, runtime, current.artifact_type)
    if (
        ArtifactService.is_internal_artifact_type(current.artifact_type)
        or (
            not is_llm_authored_artifact_type(current.artifact_type)
            and get_content_edit_action(current.artifact_type) is None
        )
        or spec is None
    ):
        raise ToolError(
            "Artifact type is not in this agent's assigned authored-artifact catalog.",
            tool_name="update_artifact",
            error_type="ArtifactNotEditable",
        )
    if canonical_json_hash(current.content) != expected_content_hash:
        raise ToolError(
            "Artifact content changed. Read the current content before retrying.",
            tool_name="update_artifact",
            error_type="ArtifactContentChanged",
        )
    if patch is not None:
        try:
            content = apply_artifact_content_patch(
                editable_artifact_content(current.artifact_type, current.content), patch
            )
            if artifact_read_only_content_keys(current.artifact_type).intersection(content):
                raise ValueError("Patch cannot include read-only fields.")
        except ValueError as exc:
            raise ToolError(
                f"{exc} Read the current field; use a unique exact passage or valid JSON path before retrying.",
                tool_name="update_artifact",
                error_type="ArtifactEditInvalid",
            ) from exc
    if content is None:
        raise ToolError(
            "Artifact content is required.", tool_name="update_artifact", error_type="ArtifactContentInvalid"
        )
    try:
        content = edited_artifact_content(current.artifact_type, current.content, content)
    except ValueError as exc:
        raise ToolError(str(exc), tool_name="update_artifact", error_type="ArtifactEditInvalid") from exc
    try:
        prepared = await AuthoredArtifactContent(conversation_id).prepare(
            current.artifact_type, content, previous=current.content
        )
        saved = await ArtifactService.update_artifact_content_state_with_context(
            artifact_id,
            prepared,
            {"stream_status": "complete"},
            message_id,
            expected_content_hash=expected_content_hash,
            # Only the deck preparer can replace conversation-scoped snapshots.
            server_managed_write=current.artifact_type == "deck",
        )
    except ArtifactContentConflict as exc:
        raise ToolError(str(exc), tool_name="update_artifact", error_type="ArtifactContentChanged") from exc
    except ArtifactContentPermissionError as exc:
        raise ToolError(str(exc), tool_name="update_artifact", error_type="ArtifactContentLocked") from exc
    except ToolDraftValidationUnavailableError as exc:
        raise ToolError(
            str(exc), tool_name="update_artifact", error_type="ArtifactValidationUnavailable", is_retryable=True
        ) from exc
    except (ArtifactContentValidationError, AuthoredArtifactValidationError, ToolDraftGenerationError) as exc:
        raise ToolError(
            artifact_content_error_message(exc),
            tool_name="update_artifact",
            error_type="ArtifactContentInvalid",
            is_retryable=False,
        ) from exc
    if saved is None:
        raise ToolError("Artifact no longer exists.", tool_name="update_artifact", error_type="ArtifactNotFound")
    yield artifact_result_delta_payload(
        artifact=saved,
        artifact_id=saved.id,
        artifact_type=saved.artifact_type,
        conversation_id=conversation_id,
        content=saved.content,
        state=saved.state,
    )
    yield {
        "saved": True,
        "artifact_ids": [saved.id],
        "artifact_type": saved.artifact_type,
        "content_hash": canonical_json_hash(saved.content),
    }
