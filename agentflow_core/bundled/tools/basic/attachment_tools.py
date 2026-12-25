"""Optional tools to author and revise immutable text attachments."""

from typing import Annotated, Any

from pydantic import Field

from agentflow_core.artifacts.attachment_formats import WORKSPACE_FILE_SOURCE_TAG
from agentflow_core.attachments import ingest_bytes
from agentflow_core.attachments.reader import TEXT_FILE_CONTENT_TYPES, TEXT_FILE_EXTENSIONS, fetch_text_attachment_bytes
from agentflow_core.context.tool_context import get_conversation_id, get_user_id
from agentflow_core.decorators import tool
from agentflow_core.first_party.builtins.attachment_reads import (
    AttachmentFileId,
    _authorized_metadata,
    _error,
    _execution_error,
    _require_tenant,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.utils.text_edits import ExactTextAmbiguous, ExactTextNotFound, replace_exact_text

logger = get_logger()

MAX_FILE_WRITE_CHARS = 262_144
_TEXT_EXTENSION_PATTERN = "|".join(sorted(extension.removeprefix(".") for extension in TEXT_FILE_EXTENSIONS))

AttachmentFilename = Annotated[
    str,
    Field(
        min_length=1,
        max_length=255,
        pattern=rf"^[^/\\\x00\s][^/\\\x00]*\.({_TEXT_EXTENSION_PATTERN})$",
        description="File name with one of the text extensions, e.g. 'q3_summary.md'; no folders.",
    ),
]
FileText = Annotated[str, Field(min_length=1, max_length=MAX_FILE_WRITE_CHARS)]


async def _store_text_file(*, filename: str, text: str, conversation_id: str | None, tenant_id: str) -> dict[str, Any]:
    extension = filename[filename.rindex(".") :].lower()
    agent_id = get_agent_id()
    return await ingest_bytes(
        content_bytes=text.encode("utf-8"),
        filename=filename,
        content_type=TEXT_FILE_CONTENT_TYPES[extension],
        agent_id=agent_id if agent_id is not None else "universal",
        conversation_id=conversation_id,
        tenant=tenant_id,
        source=WORKSPACE_FILE_SOURCE_TAG,
        uploaded_by_user_id=get_user_id(),
    )


@tool(
    name="write_file",
    label="Write File",
    description=(
        "Create a new text file (.csv, .html, .json, .md, .txt, .xml, .yaml or .yml) as a private attachment of this "
        "conversation that the user can download. filename is a plain name such as 'summary.md' (no folders); content "
        "is the complete file text, 1-262,144 characters. Returns {file_id, name, size, content_type}; read it back "
        "with read_attachment(file_id), change it with edit_file(file_id), and list your files with "
        "search_attachments(origin='generated'). Writing the same filename and content again in this conversation "
        "returns the same file_id; a different filename always creates a new file. To export an existing artifact or "
        "cached result instead, use save_as_file."
    ),
    tags=["file", "write", "attachment"],
    group="File Operations",
    icon="document_text",
)
async def write_file(
    filename: AttachmentFilename,
    content: Annotated[FileText, Field(description="The complete file text, written exactly as given.")],
) -> dict[str, Any]:
    """Store authored text as a new attachment."""
    tool_name = "write_file"
    tenant_id = _require_tenant(tool_name)
    try:
        attachment = await _store_text_file(
            filename=filename, text=content, conversation_id=get_conversation_id(), tenant_id=tenant_id
        )
    except Exception as exc:  # noqa: BLE001 - the model gets fixed text; the log keeps the cause
        raise _execution_error(
            tool_name, exc, message="The file could not be saved. Retry once.", retryable=True
        ) from exc
    logger.info("Wrote attachment file", event="tool.write_file.completed", data={"file_id": attachment["file_id"]})
    return attachment


@tool(
    name="edit_file",
    label="Edit File",
    description=(
        "Replace an exact passage in a text attachment (.csv, .html, .json, .md, .txt, .xml, .yaml or .yml) and save "
        "the result as a new attachment; the original file is left unchanged. file_id is the attachment UUID (from "
        "write_file, search_attachments or an attached-document header). By default old_text must occur exactly "
        "once in the file; set replace_all=true to replace every occurrence (for example a renamed term). "
        "new_text may be empty to delete the passage. Returns {file_id, previous_file_id, name, size, content_type, "
        "replacements}; use the new file_id for later reads and edits. Errors (VALIDATION_ERROR): old_text not "
        "found (copy it exactly from read_attachment, without the line numbers); old_text found more than once "
        "without replace_all (include more surrounding text, or set replace_all=true)."
    ),
    tags=["file", "edit", "attachment"],
    group="File Operations",
    icon="pencil_square",
)
async def edit_file(
    file_id: AttachmentFileId,
    old_text: Annotated[
        FileText,
        Field(description="Exact text to replace; must occur exactly once unless replace_all is true."),
    ],
    new_text: Annotated[
        str, Field(max_length=MAX_FILE_WRITE_CHARS, description="Replacement text; empty deletes the passage.")
    ],
    replace_all: Annotated[
        bool,
        Field(
            strict=True,
            description="true replaces every occurrence of old_text; false (default) requires exactly one.",
        ),
    ] = False,
) -> dict[str, Any]:
    """Store an edited copy of a text attachment."""
    tool_name = "edit_file"
    tenant_id = _require_tenant(tool_name)
    metadata = await _authorized_metadata(file_id, tenant_id=tenant_id, tool_name=tool_name)
    if metadata["file_type"].lower() not in TEXT_FILE_EXTENSIONS:
        raise _error(
            tool_name,
            "VALIDATION_ERROR",
            f"edit_file edits text files only ({', '.join(sorted(TEXT_FILE_EXTENSIONS))}); this file is "
            f"{metadata['file_type']}.",
        )
    if old_text == new_text:
        raise _error(tool_name, "VALIDATION_ERROR", "new_text is identical to old_text; nothing would change.")
    original = await fetch_text_attachment_bytes(metadata, tenant_id=tenant_id, tool_name=tool_name)
    try:
        text = original.decode("utf-8")
    except UnicodeDecodeError:
        raise _error(tool_name, "VALIDATION_ERROR", "This file is not valid UTF-8 text and cannot be edited.") from None
    try:
        edited, replacements = replace_exact_text(text, old_text, new_text, replace_all=replace_all)
    except ExactTextNotFound as exc:
        raise _error(
            tool_name,
            "VALIDATION_ERROR",
            f"{exc} in the file; nothing was changed. Copy old_text exactly, including whitespace and line breaks.",
        ) from None
    except ExactTextAmbiguous as exc:
        raise _error(
            tool_name,
            "VALIDATION_ERROR",
            f"{exc} in the file; nothing was changed. Include more surrounding text so it matches exactly once, "
            "or set replace_all=true to replace every occurrence.",
        ) from None
    if not edited:
        raise _error(tool_name, "VALIDATION_ERROR", "The edit would leave the file empty.")
    if len(edited) > MAX_FILE_WRITE_CHARS:
        raise _error(
            tool_name, "VALIDATION_ERROR", f"The edited file would exceed {MAX_FILE_WRITE_CHARS:,} characters."
        )
    try:
        attachment = await _store_text_file(
            filename=metadata["original_name"],
            text=edited,
            # The copy belongs to the conversation doing the edit. Read access to the source
            # conversation must not be enough to add a file to it.
            conversation_id=get_conversation_id(),
            tenant_id=tenant_id,
        )
    except Exception as exc:  # noqa: BLE001 - the model gets fixed text; the log keeps the cause
        raise _execution_error(
            tool_name, exc, message="The edited file could not be saved. Retry once.", retryable=True
        ) from exc
    logger.info(
        "Edited attachment file",
        event="tool.edit_file.completed",
        data={"file_id": attachment["file_id"], "previous_file_id": file_id},
    )
    return {
        "file_id": attachment["file_id"],
        "previous_file_id": file_id,
        "name": attachment["name"],
        "size": attachment["size"],
        "content_type": attachment["content_type"],
        "replacements": replacements,
    }
