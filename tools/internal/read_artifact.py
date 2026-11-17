"""Read exact saved artifact content in bounded, revision-consistent JSON pages."""

from __future__ import annotations

import re
from typing import Annotated, Any

from jsonpointer import JsonPointer, JsonPointerException
from pydantic import Field

from framework import ToolRuntimeContext, tool
from framework.artifacts.content_edits import ContentPath, editable_artifact_content
from framework.artifacts.json_contract import canonical_json_bytes, canonical_json_hash
from framework.artifacts.markers import ARTIFACT_ID_PATTERN
from framework.artifacts.view_controls import artifact_view_targets, view_capabilities
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.services.artifact_service import ArtifactService
from framework.tools.result_bounding import ToolResultBudgetUnavailable, count_tool_message_tokens, dumps_tool_message

ArtifactId = Annotated[str, Field(min_length=5, max_length=132, pattern=ARTIFACT_ID_PATTERN.pattern)]
_CONTENT_HASH_PATTERN = re.compile(r"^[a-f0-9]{64}$")
ContentHash = Annotated[str, Field(pattern=_CONTENT_HASH_PATTERN.pattern)]
StartChar = Annotated[int, Field(strict=True, ge=0)]
MaxChars = Annotated[int, Field(strict=True, ge=1, le=8192)]


@tool(
    label="Read Artifact",
    description=(
        "Read saved artifact content from the current conversation without truncating it. "
        "Returns a page of its exact JSON representation, total_chars, content_hash and next_start_char. "
        "Start at start_char=0 with content_hash omitted or null; never invent a hash. "
        "Follow next_start_char with the returned content_hash until next_start_char is null. "
        "Concatenate content_fragment values in order to recover the complete JSON content. "
        "If the artifact changes between pages, restart at start_char=0 with content_hash=null; never combine hashes. "
        "Use path (a JSON pointer, e.g. /content) to page only a field for a focused patch. "
        "All pages use the whole-document content_hash, including field reads. "
        "The root exposes editable content; use an explicit path to inspect saved read-only calculation results. "
        "For view-only requests, view_components lists open components and their interact_artifact operations. "
        "Read all pages only for a complete rewrite; never reconstruct unseen content from a summary."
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
    start_char: StartChar = 0,
    max_chars: MaxChars = 4096,
    content_hash: ContentHash | None = None,
    path: ContentPath = "",
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Return one exact content page from an artifact in the calling conversation.

    Args:
        artifact_id: Exact saved artifact ID.
        start_char: Zero-based first character of the page in the JSON representation.
        max_chars: Most characters in this page, 1-8192.
        content_hash: Omit or pass null on the first page and on restart. Use the returned hash for subsequent pages.
        path: JSON pointer within the saved content; keep it unchanged while paging a field.
    """
    if not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
        raise ToolError("Invalid artifact_id.", tool_name="read_artifact")
    if content_hash is not None and _CONTENT_HASH_PATTERN.fullmatch(content_hash) is None:
        raise ToolError("Invalid content_hash.", tool_name="read_artifact")
    if start_char > 0 and content_hash is None:
        raise ToolError("content_hash is required for subsequent pages.", tool_name="read_artifact")
    model = runtime.execution.result_model
    budget_tokens = runtime.execution.result_budget_tokens
    if model is None or budget_tokens is None:
        raise ToolError(
            "read_artifact requires an agent run with a resolved model tool-result budget.",
            tool_name="read_artifact",
        )
    conversation_id = runtime.conversation.conversation_id
    user_id = runtime.identity.user_id
    if not conversation_id or not user_id:
        raise ToolError(
            "read_artifact requires an authenticated conversation context.",
            tool_name="read_artifact",
            error_type="ArtifactReadForbidden",
        )
    db = await get_database()
    if not await db.verify_conversation_access(conversation_id, user_id, required_access_level="viewer"):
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
    current_hash = canonical_json_hash(artifact.content)
    if content_hash is not None and content_hash != current_hash:
        raise ToolError(
            "Artifact content changed between pages. Restart with start_char=0 and content_hash=null.",
            tool_name="read_artifact",
            error_type="ArtifactContentChanged",
        )
    try:
        selected = JsonPointer(path).resolve(
            artifact.content if path else editable_artifact_content(artifact.artifact_type, artifact.content)
        )
    except JsonPointerException as exc:
        raise ToolError(
            "Content path does not exist.", tool_name="read_artifact", error_type="ArtifactPathNotFound"
        ) from exc
    serialized = canonical_json_bytes(selected).decode("utf-8")
    if start_char > len(serialized):
        raise ToolError("start_char exceeds total_chars.", tool_name="read_artifact")
    end = min(start_char + max_chars, len(serialized))
    result = {
        "artifact_id": artifact.id,
        "artifact_type": artifact.artifact_type,
        "content_hash": current_hash,
        "path": path,
        "start_char": start_char,
        "total_chars": len(serialized),
        "next_start_char": end if end < len(serialized) else None,
        "content_fragment": serialized[start_char:end],
    }
    if start_char == 0 and runtime.client.artifact_viewer_id:
        result.update(view_capabilities(await artifact_view_targets(artifact, runtime)))
    page_message = {
        "role": "tool",
        "name": "read_artifact",
        "tool_call_id": runtime.execution.call_id,
        "content": dumps_tool_message(result),
    }
    try:
        page_tokens = count_tool_message_tokens(page_message, model=model)
    except ToolResultBudgetUnavailable as exc:
        raise ToolError(str(exc), tool_name="read_artifact", error_type="ContextBudgetUnavailable") from exc
    if page_tokens > budget_tokens:
        raise ToolError(
            "Artifact page exceeds the model tool-result budget. Request a smaller max_chars.",
            tool_name="read_artifact",
            error_type="ArtifactPageTooLarge",
        )
    return result
