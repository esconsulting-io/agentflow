"""Give an already-authorized, completely rendered reader page a sealed source handle."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from framework.citations.authority import CitationSourceText
from framework.citations.handles import Citation, citation_handle_ordinal
from framework.citations.store import assign_citation_handles, citation_source_key

if TYPE_CHECKING:
    from framework.execution.runtime_context import ToolRuntimeContext


def source_text_sha256(text: str) -> str:
    """Hash a large extraction without allocating a second complete UTF-8 copy."""
    digest = hashlib.sha256()
    for offset in range(0, len(text), 65_536):
        digest.update(text[offset : offset + 65_536].encode("utf-8"))
    return digest.hexdigest()


async def cited_read_page(page: str, citation: Citation, *, runtime: ToolRuntimeContext | None) -> str:
    if runtime is None or runtime.conversation.conversation_id is None:
        return page
    conversation_id = runtime.conversation.conversation_id
    handles = await assign_citation_handles(conversation_id, [citation])
    handle = handles[citation_source_key(citation)]
    rendered = f"**Citation handle:** {handle}\n\n{page}"
    return CitationSourceText(
        rendered,
        {
            "conversation_id": conversation_id,
            "source_call_id": runtime.execution.call_id,
            "kind": "read",
            "content_format": "json",
            "sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
            "ordinals": [citation_handle_ordinal(handle)],
        },
    )
