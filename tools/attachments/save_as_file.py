"""Save a self-generated artifact or cached query result as a file_id.

Bridges the gap between the agent's own outputs (reports, magazines, cached
warehouse query results) and the attachment-id contract that ``send_email``,
``send_slack_message``, etc. consume. The agent calls this tool to convert an
``art_xxx`` or ``cr_xxx`` reference into a real attachment row, then drops the
returned ``file_id`` into ``<draft_email attachments=[{...}]>``.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from pydantic import Field

from framework import ToolRuntimeContext
from framework.artifacts.artifact_service import ArtifactService
from framework.artifacts.attachment_formats import CACHE_FORMATS, cache_source_tag
from framework.attachments import ingest_bytes
from framework.attachments.artifact_export import materialize_artifact_attachment, render_query_result
from framework.attachments.saved_file import SavedFileResult
from framework.context.tool_context import get_tenant_id
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.first_party.builtins.cached_result import cached_tool_result_for_export
from framework.observability.enhanced_logger import get_logger
from framework.observability.usage_context import get_agent_id

logger = get_logger()
_TOOL_NAME = "save_as_file"
_MAX_REF_CHARS = len("art_") + 128


@tool(
    name=_TOOL_NAME,
    label="Save As File",
    description=(
        "Convert an existing artifact (art_xxx) or cached query result (cr_xxx) into a downloadable file_id. "
        "Use this immediately before drafting an outbound message when you want to attach an existing result. "
        "Use the export format shown for that reference in conversation context. "
        "The returned {file_id, name} drops straight into <draft_email attachments=[...]>. "
        "To let the user download the file in chat, present the exact returned artifact_ids reference with "
        '<artifact ref="art_xxx" />. Do not print the file metadata as JSON.'
        " To author a new text file, use write_file."
    ),
    tags=["attachment", "export"],
    group="Agent Capabilities",
    icon="save",
    show_in_timeline=False,
)
async def save_as_file(
    ref: Annotated[str, Field(max_length=_MAX_REF_CHARS)],
    format: Literal["docx", "pdf", "html", "csv", "xlsx", "mp3"],
    sheet_name: str | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Save an artifact/cache reference as an attachment file_id.

    Args:
        ref: ``art_xxx`` (artifact) or ``cr_xxx`` (cached query result).
        format: Output format supported by the referenced artifact or cached result.
        sheet_name: Exact worksheet name for spreadsheet CSV export; required for multi-sheet workbooks.

    Returns:
        ``{file_id, name, size, content_type, artifact_ids}``. Present the saved-file artifact reference for downloads.
    """
    if not isinstance(ref, str) or not ref:
        raise ToolError("ref is required (art_xxx or cr_xxx).", tool_name=_TOOL_NAME)
    if ref != ref.strip():
        raise ToolError("ref must not contain surrounding whitespace.", tool_name=_TOOL_NAME)

    tenant = get_tenant_id()
    if not tenant:
        raise ToolError("Tenant context is required to save attachments.", tool_name=_TOOL_NAME)

    raw_conversation_id = runtime.conversation.conversation_id
    if (
        not isinstance(raw_conversation_id, str)
        or not raw_conversation_id
        or raw_conversation_id != raw_conversation_id.strip()
    ):
        raise ToolError(f"{_TOOL_NAME} requires a conversation context.", tool_name=_TOOL_NAME)
    conversation_id = raw_conversation_id
    message_id = runtime.conversation.message_id
    if not isinstance(message_id, str) or not message_id or message_id != message_id.strip():
        raise ToolError(f"{_TOOL_NAME} requires a message context.", tool_name=_TOOL_NAME)

    if ref.startswith("art_"):
        result = await materialize_artifact_attachment(
            artifact_id=ref,
            fmt=format,
            conversation_id=conversation_id,
            tenant=tenant,
            sheet_name=sheet_name,
        )
        return await _present_saved_file(result, conversation_id=conversation_id, message_id=message_id)
    if ref.startswith("cr_"):
        if sheet_name is not None:
            raise ToolError("sheet_name is only supported for spreadsheet CSV exports.", tool_name=_TOOL_NAME)
        content_bytes, filename, content_type = await _build_from_cache(ref, conversation_id, format, runtime=runtime)
        source = cache_source_tag(format)
    else:
        raise ToolError(
            f"Unrecognized ref '{ref}'. Expected 'art_*' (artifact) or 'cr_*' (cached query result).",
            tool_name=_TOOL_NAME,
        )

    agent_id = get_agent_id() or "universal"

    result = await ingest_bytes(
        content_bytes=content_bytes,
        filename=filename,
        content_type=content_type,
        agent_id=agent_id,
        conversation_id=conversation_id,
        tenant=tenant,
        source=source,
    )

    logger.info(
        "Saved attachment as file",
        event="attachment.save_as_file.complete",
        data={
            "ref": ref,
            "format": format,
            "source": source,
            "file_id": result["file_id"],
            "size": result["size"],
        },
    )
    return await _present_saved_file(result, conversation_id=conversation_id, message_id=message_id)


async def _present_saved_file(result: dict[str, Any], *, conversation_id: str, message_id: str) -> dict[str, Any]:
    content = SavedFileResult(**result).model_dump()
    artifact = await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type="saved_file",
        content=content,
        created_by_part_id=message_id,
    )
    return {**content, "artifact_ids": [artifact.id]}


async def _build_from_cache(
    cache_id: str, conversation_id: str, fmt: str, *, runtime: ToolRuntimeContext
) -> tuple[bytes, str, str]:
    """Export the complete authorized source behind an issued conversation reference."""
    if fmt not in CACHE_FORMATS:
        legal = ", ".join(sorted(CACHE_FORMATS))
        raise ToolError(
            f"Format '{fmt}' is not valid for cached query results. Legal formats: {legal}.",
            tool_name=_TOOL_NAME,
        )

    if runtime.conversation.conversation_id != conversation_id:
        raise ToolError("Cached result export requires the current conversation.", tool_name=_TOOL_NAME)
    try:
        data = await cached_tool_result_for_export(cache_id, runtime=runtime)
    except ToolError as error:
        raise ToolError(
            error.message,
            tool_name=_TOOL_NAME,
            error_type=error.error_type,
            details=error.details,
            is_retryable=error.is_retryable,
        ) from error

    return await asyncio.to_thread(render_query_result, data, fmt, fallback_title=cache_id)
