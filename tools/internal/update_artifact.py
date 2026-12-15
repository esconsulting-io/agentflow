"""Persist a targeted or complete authored-artifact revision with snapshot conflict detection."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Any

from pydantic import Field, JsonValue

from framework import ToolRuntimeContext, tool
from framework.artifacts import is_llm_authored_artifact_type, list_artifacts
from framework.artifacts.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL, ArtifactService
from framework.artifacts.authored_content import AuthoredArtifactContent, AuthoredArtifactValidationError
from framework.artifacts.content_edits import (
    ArtifactContentPatch,
    apply_artifact_content_patch,
    editable_artifact_content,
    edited_artifact_content,
)
from framework.artifacts.defaults import artifact_read_only_content_keys
from framework.artifacts.generation_errors import artifact_content_error_message
from framework.artifacts.json_contract import canonical_json_hash
from framework.artifacts.markers import ARTIFACT_ID_PATTERN
from framework.artifacts.progress import artifact_result_delta_payload
from framework.artifacts.specs import ArtifactContentValidationError, get_content_edit_action
from framework.artifacts.writer import ArtifactContentPermissionError
from framework.attachments import artifact_export  # noqa: F401  # Install draft file lookup and materialization.
from framework.database.base import ArtifactContentConflict
from framework.database.connection import get_database
from framework.database.conversation_grant_store import ConversationGrantStore
from framework.domain_errors import ToolDraftGenerationError
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import filter_runtime_resource_catalog
from framework.tools.draft import ToolDraftValidationUnavailableError


@tool(
    side_effects="once",
    label="Update Artifact",
    description=(
        "Edit an existing authored artifact in this conversation, preserving its ID and open panel. "
        "Read it with read_artifact and pass its content_hash as expected_content_hash. "
        "This is the only way to change a saved artifact; an artifact tag always creates a new one. "
        "Supply exactly one of patch or content. Prefer patch for focused edits: format=text uses operations "
        "with a JSON pointer path, unique old_text and new_text; format=json_patch uses RFC 6902 operations. "
        "All operations must succeed and the full candidate must validate before one conditional save. "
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
        expected_content_hash: Exact whole-content hash returned by read_artifact; never invent a hash.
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
    scope = list(runtime.resources.artifacts) if runtime.resources.artifacts is not None else None
    catalog = filter_runtime_resource_catalog(
        await list_artifacts(db=db, agent_id=agent_id, scope=scope), resource_type="artifact_type"
    )
    if (
        ArtifactService.is_internal_artifact_type(current.artifact_type)
        or (
            not is_llm_authored_artifact_type(current.artifact_type)
            and get_content_edit_action(current.artifact_type) is None
        )
        or not any(spec.name == current.artifact_type for spec in catalog)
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
