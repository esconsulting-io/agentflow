"""Render attached documents without initializing prompt discovery."""

from __future__ import annotations

from dataclasses import dataclass

from agentflow_core.attachment_policy import MAX_ATTACHMENT_CONTEXT_TOKENS
from agentflow_core.context.system_context import (
    named_context_block,
)
from agentflow_core.image_formats import VISION_FILE_TYPES
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


def _middle_truncate(
    text: str,
    *,
    max_chars: int,
    head_chars: int,
    tail_chars: int,
) -> str:
    if max_chars <= 0:
        return text
    if len(text) <= max_chars:
        return text
    head = text[: max(0, head_chars)]
    tail = text[-max(0, tail_chars) :] if tail_chars > 0 else ""
    skipped = max(0, len(text) - len(head) - len(tail))
    return f"{head}(truncated {skipped} characters){tail}"


PROCESSING_ATTACHMENT_BODY = "Content not yet extracted; retry shortly or open the file with your file tools."


@dataclass(frozen=True, slots=True)
class AttachedDocument:
    """One uploaded attachment as the ``<attached_document>`` block renders it.

    ``text`` is the extracted text, or the parser's summary when it extracted none. ``processing_error``
    is set only when the attachment is not ready.
    """

    file_id: str
    filename: str
    file_type: str
    status: str
    processing_error: str | None
    text: str
    page_count: int | None
    preview_truncated: bool


MAX_DOCUMENT_CHARS = 200_000


DOCUMENT_HEAD_CHARS = 100_000


DOCUMENT_TAIL_CHARS = 100_000


def render_attached_document(
    document: AttachedDocument,
    *,
    max_chars: int = MAX_DOCUMENT_CHARS,
    head_chars: int = DOCUMENT_HEAD_CHARS,
    tail_chars: int = DOCUMENT_TAIL_CHARS,
) -> str:
    """Render one uploaded attachment as the ``<attached_document>`` block every attachment path shares."""
    file_id = document.file_id
    filename = document.filename
    if document.status != "ready":
        # A still-processing attachment has no extracted content; a marker plus
        # a recovery sentence keeps the placeholder from reading as the body.
        if document.processing_error is not None:
            body = document.processing_error
        elif document.status == "processing":
            body = PROCESSING_ATTACHMENT_BODY
        elif document.file_type in VISION_FILE_TYPES:
            body = "No description is available; view the image with view_file(source=<this attachment UUID>)."
        else:
            body = "Content is unavailable; use read_attachment with this attachment UUID."
        return named_context_block(
            "attached_document",
            body,
            attrs={"id": file_id, "file": filename, "type": "file", "status": document.status},
        )

    text = document.text
    page_count = document.page_count
    source_was_truncated = document.preview_truncated

    def render(candidate_max_chars: int) -> tuple[str, bool]:
        truncated = source_was_truncated or candidate_max_chars < len(text)
        if candidate_max_chars == 0:
            candidate = ""
        else:
            candidate_head_chars = head_chars
            candidate_tail_chars = tail_chars
            if candidate_head_chars + candidate_tail_chars > candidate_max_chars:
                candidate_head_chars = candidate_max_chars // 2
                candidate_tail_chars = candidate_max_chars - candidate_head_chars
            candidate = _middle_truncate(
                text,
                max_chars=candidate_max_chars,
                head_chars=candidate_head_chars,
                tail_chars=candidate_tail_chars,
            )
        if truncated:
            candidate = (
                f"{candidate}\n\n[Inline attachment content is limited to "
                f"{MAX_ATTACHMENT_CONTEXT_TOKENS:,} tokens for this turn. "
                "Read the complete original with read_attachment(file_id=<this UUID>), continuing from each page's "
                "Next start_line, or find a passage with search_attachment_text(pattern, file_id=<this UUID>).]"
            )
        attrs: dict[str, object | None] = {
            "id": file_id,
            "file": filename,
            "type": "file",
            "status": "partial" if truncated else None,
            "page_count": page_count,
        }
        return named_context_block("attached_document", candidate, attrs=attrs), truncated

    def fits_context_limit(tag: str) -> bool:
        try:
            # LiteLLM's default tokenizer: the attachment is sized before any model is chosen.
            from litellm import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: litellm loads only to size attachments
                token_counter,
            )

            return token_counter(text=tag) <= MAX_ATTACHMENT_CONTEXT_TOKENS
        except Exception:  # noqa: BLE001 - byte bound is a safe upper bound when tokenizer lookup fails
            logger.debug("Attachment token count failed; using the byte bound", exc_info=True)
            return len(tag.encode("utf-8")) <= MAX_ATTACHMENT_CONTEXT_TOKENS

    candidate_limit = max_chars if max_chars > 0 else len(text)
    tag, _ = render(candidate_limit)
    if fits_context_limit(tag):
        return tag

    low, high = 0, candidate_limit
    while low < high:
        middle = (low + high + 1) // 2
        candidate, _ = render(middle)
        if fits_context_limit(candidate):
            low = middle
        else:
            high = middle - 1

    tag, _ = render(low)
    return tag
