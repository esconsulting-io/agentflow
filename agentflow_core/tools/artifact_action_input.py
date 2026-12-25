"""Create a validated, assigned authored artifact and return its durable identity."""

from __future__ import annotations

from agentflow_core import ToolRuntimeContext
from agentflow_core.artifacts import is_llm_authored_artifact_type
from agentflow_core.artifacts.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL, ArtifactService
from agentflow_core.artifacts.attachment_formats import artifact_export_formats
from agentflow_core.artifacts.authored_content import AuthoredArtifactContent, AuthoredArtifactValidationError
from agentflow_core.artifacts.generation_errors import artifact_content_error_message
from agentflow_core.artifacts.progress import terminal_artifact_state
from agentflow_core.artifacts.specs import ArtifactContentValidationError
from agentflow_core.attachments import artifact_export  # noqa: F401  # Install draft file lookup and materialization.
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.domain_errors import ToolDraftGenerationError
from agentflow_core.exceptions import ToolError
from agentflow_core.runtime_resources.artifacts import tool_artifact_spec
from agentflow_core.streaming.artifact_parsers import new_artifact_xml_type, parse_artifact_xml
from agentflow_core.tools.draft import ToolDraftValidationUnavailableError


async def save_action_input(
    content: str,
    *,
    runtime: ToolRuntimeContext,
    tool_name: str,
    export_format: str | None = None,
    sheet_name: str | None = None,
) -> ArtifactData:
    """Persist a single assigned XML document only if the requested operation supports it."""
    xml = content.strip()
    try:
        artifact_type = new_artifact_xml_type(xml)
    except ValueError as exc:
        raise ToolError(str(exc), tool_name=tool_name) from exc
    conversation_id = runtime.conversation.conversation_id
    message_id = runtime.conversation.message_id
    agent_id = runtime.identity.agent_id
    user_id = runtime.identity.user_id
    if not conversation_id or not message_id or not agent_id or not user_id:
        raise ToolError(f"{tool_name} requires an agent conversation context.", tool_name=tool_name)
    db = await get_database()
    if not await ConversationGrantStore(db).verify_conversation_access(
        conversation_id, user_id, required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL
    ):
        raise ToolError(
            "Artifact creation requires write access to this conversation.",
            tool_name=tool_name,
            error_type="ArtifactWriteForbidden",
        )
    spec = await tool_artifact_spec(db, runtime, artifact_type)
    if (
        ArtifactService.is_internal_artifact_type(artifact_type)
        or not is_llm_authored_artifact_type(artifact_type)
        or spec is None
    ):
        raise ToolError(
            "Artifact type is not in this agent's assigned authored-artifact catalog.",
            tool_name=tool_name,
            error_type="ArtifactNotCreatable",
        )
    if export_format is None:
        if not spec.requires_review:
            raise ToolError(f"Artifact type {artifact_type!r} has no user review.", tool_name=tool_name)
    elif export_format not in artifact_export_formats(artifact_type):
        raise ToolError(f"Cannot export {artifact_type} as {export_format}.", tool_name=tool_name)
    elif sheet_name is not None and (artifact_type != "spreadsheet" or export_format != "csv"):
        raise ToolError("sheet_name is only supported for spreadsheet CSV exports.", tool_name=tool_name)
    try:
        parsed = parse_artifact_xml(artifact_type, xml)
        if parsed.get("parse_error"):
            raise AuthoredArtifactValidationError("Invalid artifact XML. Follow the assigned artifact specification.")
        prepared = await AuthoredArtifactContent(conversation_id).prepare(artifact_type, parsed)
        return await ArtifactService.create_artifact_with_context(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=prepared,
            created_by_part_id=message_id,
            state=terminal_artifact_state(artifact_type, "complete"),
        )
    except ToolDraftValidationUnavailableError as exc:
        raise ToolError(
            str(exc), tool_name=tool_name, error_type="ArtifactValidationUnavailable", is_retryable=True
        ) from exc
    except (ArtifactContentValidationError, AuthoredArtifactValidationError, ToolDraftGenerationError) as exc:
        raise ToolError(
            artifact_content_error_message(exc),
            tool_name=tool_name,
            error_type="ArtifactContentInvalid",
            is_retryable=False,
        ) from exc
