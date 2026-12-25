"""Give an already-authorized, completely rendered reader page a sealed source handle."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from agentflow_core.citations.handles import Citation, citation_handle_ordinal
from agentflow_core.citations.source_result import CitationSourceText
from agentflow_core.citations.store import assign_citation_handles, citation_source_key

if TYPE_CHECKING:
    from agentflow_core.execution.runtime_context import ToolRuntimeContext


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
