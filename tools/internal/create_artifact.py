"""Create a validated, assigned authored artifact and return its durable identity."""

from __future__ import annotations

from collections.abc import AsyncIterator
from copy import deepcopy
from typing import Annotated, Any

from pydantic import Field, JsonValue

from framework import ToolRuntimeContext, tool
from framework.artifacts import is_llm_authored_artifact_type, list_artifacts
from framework.artifacts.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL, ArtifactService
from framework.artifacts.authored_content import AuthoredArtifactContent, AuthoredArtifactValidationError
from framework.artifacts.generation_errors import artifact_content_error_message
from framework.artifacts.json_contract import canonical_json_hash
from framework.artifacts.progress import artifact_result_delta_payload, terminal_artifact_state
from framework.artifacts.specs import ARTIFACT_TYPE_MAX_LENGTH, ARTIFACT_TYPE_PATTERN, ArtifactContentValidationError
from framework.attachments import artifact_export  # noqa: F401  # Install draft file lookup and materialization.
from framework.database.connection import get_database
from framework.database.conversation_grant_store import ConversationGrantStore
from framework.domain_errors import ToolDraftGenerationError
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import filter_runtime_resource_catalog
from framework.tools.draft import ToolDraftValidationUnavailableError


@tool(
    label="Create Artifact",
    description=(
        "Create a new authored artifact in this conversation and return its real saved ID. "
        "To instantiate its saved example unchanged, set use_template=true "
        "and omit content; this copies the full saved data without regenerating template wiring. "
        "Use this only when the supplied example matches the requested result; it may contain demo or dated data. "
        "For new authored data, supply complete content JSON and leave use_template=false. "
        "Use this when you need the new ID for another tool in the same turn, such as save_as_file or an attachment. "
        'Present the returned artifact_ids with <artifact ref="art_xxx" />; do not also emit a new content tag. '
        "Match each ID to its own result preview, not parallel completion order. "
        "For edits, use read_artifact and update_artifact instead."
    ),
    tags=["artifact", "authoring"],
    group="Agent Capabilities",
    icon="description",
    auth=None,
    supports_async=False,
    cache="never",
)
async def create_artifact(
    artifact_type: Annotated[
        str,
        Field(
            min_length=1,
            max_length=ARTIFACT_TYPE_MAX_LENGTH,
            pattern=ARTIFACT_TYPE_PATTERN.pattern,
            description=(
                "Exact artifact type name from your assigned artifact catalog, as passed to load_artifact_spec."
            ),
        ),
    ],
    content: Annotated[
        dict[str, JsonValue] | None,
        Field(
            description=(
                "Complete artifact content JSON matching the loaded spec's schema. Required unless use_template is "
                "true; must be omitted when it is."
            )
        ),
    ] = None,
    use_template: Annotated[
        bool,
        Field(
            strict=True,
            description=(
                "true copies the spec's saved example unchanged instead of content; fails when the type has none."
            ),
        ),
    ] = False,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncIterator[dict[str, Any]]:
    """Persist only a valid artifact; yield its saved snapshot before confirming creation."""
    conversation_id = runtime.conversation.conversation_id
    message_id = runtime.conversation.message_id
    agent_id = runtime.identity.agent_id
    user_id = runtime.identity.user_id
    if not conversation_id or not message_id or not agent_id or not user_id:
        raise ToolError("create_artifact requires an agent conversation context.", tool_name="create_artifact")
    if (use_template and content is not None) or (not use_template and content is None):
        raise ToolError(
            "Supply content or set use_template=true, but not both.",
            tool_name="create_artifact",
            error_type="ArtifactInputInvalid",
        )
    db = await get_database()
    if not await ConversationGrantStore(db).verify_conversation_access(
        conversation_id, user_id, required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL
    ):
        raise ToolError(
            "Artifact creation requires write access to this conversation.",
            tool_name="create_artifact",
            error_type="ArtifactWriteForbidden",
        )
    scope = list(runtime.resources.artifacts) if runtime.resources.artifacts is not None else None
    catalog = filter_runtime_resource_catalog(
        await list_artifacts(db=db, agent_id=agent_id, scope=scope), resource_type="artifact_type"
    )
    spec = next((item for item in catalog if item.name == artifact_type), None)
    if (
        ArtifactService.is_internal_artifact_type(artifact_type)
        or not is_llm_authored_artifact_type(artifact_type)
        or spec is None
    ):
        raise ToolError(
            "Artifact type is not in this agent's assigned authored-artifact catalog.",
            tool_name="create_artifact",
            error_type="ArtifactNotCreatable",
        )
    if use_template:
        if spec.mdx_source is None or spec.example_data is None:
            raise ToolError(
                "This artifact type has no saved template data. Supply its authored content instead.",
                tool_name="create_artifact",
                error_type="ArtifactTemplateUnavailable",
            )
        content = deepcopy(spec.example_data)
    if content is None:
        raise ToolError(
            "Artifact content is required.", tool_name="create_artifact", error_type="ArtifactContentInvalid"
        )
    try:
        prepared = await AuthoredArtifactContent(conversation_id).prepare(artifact_type, content)
        saved = await ArtifactService.create_artifact_with_context(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=prepared,
            created_by_part_id=message_id,
            state=terminal_artifact_state(artifact_type, "complete"),
        )
    except ToolDraftValidationUnavailableError as exc:
        raise ToolError(
            str(exc), tool_name="create_artifact", error_type="ArtifactValidationUnavailable", is_retryable=True
        ) from exc
    except (ArtifactContentValidationError, AuthoredArtifactValidationError, ToolDraftGenerationError) as exc:
        raise ToolError(
            artifact_content_error_message(exc),
            tool_name="create_artifact",
            error_type="ArtifactContentInvalid",
            is_retryable=False,
        ) from exc
    snapshot = artifact_result_delta_payload(
        artifact=saved,
        artifact_id=saved.id,
        artifact_type=saved.artifact_type,
        conversation_id=conversation_id,
        content=saved.content,
        state=saved.state,
    )
    yield snapshot
    yield {
        "saved": True,
        "artifact_ids": [saved.id],
        "artifact_type": saved.artifact_type,
        "content_hash": canonical_json_hash(saved.content),
        **({"preview": snapshot["preview"]} if "preview" in snapshot else {}),
    }
