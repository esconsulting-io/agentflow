"""
Prompt context aggregation utilities.

This module centralizes how we turn:
- KB search results (from `framework.knowledge.multi_kb_search`)
- Uploaded file attachments (from `framework.attachments`)
and additional entity context (e.g. Salesforce @ mentions)
into a compact, deterministic LLM input string.

Goals:
- Single source of truth (avoid duplicated template logic in endpoints)
- Deterministic output ordering
- Token/char minimization with sane caps
"""

from __future__ import annotations

from dataclasses import dataclass
import html
from pathlib import PurePosixPath
import re
from typing import Any

from framework.attachments.policy import MAX_ATTACHMENT_CONTEXT_TOKENS
from framework.context.entity_resolvers import ResolvedMention, UnavailableContextRef
from framework.image_formats import VISION_FILE_TYPES
from framework.knowledge.kb_search_model_view import build_kb_chunk_model_view
from framework.llm.model_registry import get_model_context_window
from framework.logging.enhanced_logger import get_logger
from framework.prompts.system_context import (
    data_provenance_disclosure,
    escape_context_body,
    named_context_block,
    wrap_turn_context,
)
from framework.prompts.utils import xml_attr
from framework.security.redaction import exception_log_data
from framework.utils.token_count import count_text_tokens

logger = get_logger()

MAX_AUTOMATIC_KB_TOKENS = 16_384


@dataclass(frozen=True)
class AggregatedInput:
    llm_input: str
    kb_ids: list[str]
    kb_results_total: int
    kb_results_included: int
    file_count: int
    entity_count: int
    enrichment_data: dict[str, Any] | None = None  # Structured enrichment for DB persistence


TURN_INPUT_ENRICHMENT_KEY = "turn_input"
TURN_INPUT_KIND_TEXT = "text"
TURN_INPUT_KIND_PARTS = "parts"


def build_turn_input_artifact(content: str | list[dict[str, Any]]) -> dict[str, Any]:
    """Build the persisted replay artifact for a model-visible user turn."""
    if isinstance(content, str):
        return {"kind": TURN_INPUT_KIND_TEXT, "content": replay_turn_content(content)}
    if isinstance(content, list) and all(isinstance(part, dict) for part in content):
        return {"kind": TURN_INPUT_KIND_PARTS, "content": replay_turn_content(content)}
    raise ValueError("turn input content must be a string or a list of content-part objects")


def extract_turn_input_content(
    turn_input: dict[str, Any] | None,
) -> str | list[dict[str, Any]] | None:
    """Extract persisted model-visible user-turn content from a conversation part."""
    if turn_input is None:
        return None
    if not isinstance(turn_input, dict):
        raise ValueError("turn input payload must be an object")

    kind = turn_input.get("kind")
    content = turn_input.get("content")
    if kind == TURN_INPUT_KIND_TEXT:
        if not isinstance(content, str):
            raise ValueError("text turn input must contain string content")
        return replay_turn_content(content)
    if kind == TURN_INPUT_KIND_PARTS:
        if not isinstance(content, list) or any(not isinstance(part, dict) for part in content):
            raise ValueError("parts turn input must contain a list of content-part objects")
        return replay_turn_content(content)
    raise ValueError(f"unsupported turn input kind: {kind!r}")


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
DEFERRED_ATTACHMENT_BODY = (
    "Content was omitted from this turn because the remaining model context was insufficient. "
    "The original attachment is still available; read it with read_attachment(file_id=<this attachment UUID>), "
    "continuing from each page's Next start_line."
)

DEFERRED_IMAGE_ATTACHMENT_BODY = (
    "Image description omitted from history. If the image is not shown with this message, view it with "
    "view_file(source=<this attachment UUID>)."
)

_ATTACHED_DOCUMENT_TAG_RE = re.compile(
    r'(?P<open><attached_document\b(?=[^>]*\bid="[^"]+")(?=[^>]*\bfile="[^"]+")'
    r'(?=[^>]*\btype="file")(?P<attrs>[^>]*)>)(?P<body>.*?)(?P<close></attached_document>)',
    re.DOTALL,
)
_TURN_CONTEXT_RE = re.compile(r"<turn_context\b[^>]*>.*?</turn_context>", re.DOTALL)
_ATTACHMENT_STATUS_RE = re.compile(r'\sstatus="[^"]*"')
_ATTACHMENT_FILE_RE = re.compile(r'\bfile="(?P<file>[^"]*)"')


def _deferred_body(attrs: str) -> str:
    """The body a deferred attachment replays with: images point to ``view_file``, documents to ``read_attachment``."""
    file_match = _ATTACHMENT_FILE_RE.search(attrs)
    is_image = file_match is not None and PurePosixPath(html.unescape(file_match.group("file"))).suffix.lower() in (
        VISION_FILE_TYPES
    )
    return DEFERRED_IMAGE_ATTACHMENT_BODY if is_image else DEFERRED_ATTACHMENT_BODY


def _defer_document_tag(match: re.Match[str]) -> str:
    """Replace one document body while retaining its UUID/title manifest."""
    attrs = match.group("attrs")
    attrs = _ATTACHMENT_STATUS_RE.sub(' status="deferred"', attrs, count=1)
    if 'status="deferred"' not in attrs:
        attrs = f'{attrs} status="deferred"'
    return f"<attached_document{attrs}>{_deferred_body(attrs)}</attached_document>"


def _point_deferred_images_to_view_file(text: str) -> str:
    """Re-render image attachments a stored turn deferred with the ``read_attachment`` body."""

    def _replace(match: re.Match[str]) -> str:
        if 'status="deferred"' not in match.group("attrs") or match.group("body") != DEFERRED_ATTACHMENT_BODY:
            return match.group(0)
        return f"{match.group('open')}{_deferred_body(match.group('attrs'))}{match.group('close')}"

    return _ATTACHED_DOCUMENT_TAG_RE.sub(_replace, text)


def _defer_next_attached_document_tag(content: str) -> tuple[str, bool]:
    matches = list(_ATTACHED_DOCUMENT_TAG_RE.finditer(content))
    for match in reversed(matches):
        attrs = match.group("attrs")
        status_match = re.search(r'status="([^"]*)"', attrs)
        if status_match and status_match.group(1) not in {"ready", "inline", "partial"}:
            continue
        replacement = _defer_document_tag(match)
        return content[: match.start()] + replacement + content[match.end() :], True
    return content, False


def defer_next_attached_document(content: Any) -> tuple[Any, bool]:
    """Defer the last inline attachment body in a message, if one is present.

    The returned value keeps every attachment tag's ``id`` and ``file``
    attributes, so a context-budget fallback still gives the agent a complete
    UUID/title manifest for explicit ``read_attachment`` retrieval. Only ready inline
    document bodies are deferred; processing, unavailable, and already-deferred
    markers are left intact.
    """

    if isinstance(content, str):
        contexts = list(_TURN_CONTEXT_RE.finditer(content))
        for context in reversed(contexts):
            updated_context, changed = _defer_next_attached_document_tag(context.group(0))
            if changed:
                return content[: context.start()] + updated_context + content[context.end() :], True
        return content, False

    if isinstance(content, list):
        copied = list(content)
        for index in range(len(copied) - 1, -1, -1):
            part = copied[index]
            if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                continue
            updated, changed = defer_next_attached_document(part["text"])
            if changed:
                copied[index] = {**part, "text": updated}
                return copied, True
        return content, False

    return content, False


def replay_turn_content(content: str | list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    """A user turn as history replays it: attachment manifests and image references, no file payloads or pixels."""
    if isinstance(content, str):
        stripped = content
        while True:
            stripped, changed = defer_next_attached_document(stripped)
            if not changed:
                return _point_deferred_images_to_view_file(stripped)

    stripped_parts = [part for part in content if part.get("type") != "image_url"]
    while True:
        updated, changed = defer_next_attached_document(stripped_parts)
        if not changed:
            return [
                {**part, "text": _point_deferred_images_to_view_file(part["text"])}
                if part.get("type") == "text" and isinstance(part.get("text"), str)
                else part
                for part in updated
            ]
        stripped_parts = updated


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
            from litellm import token_counter  # noqa: PLC0415  # LAYER-1: litellm loads only to size attachments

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


def _group_kb_results(
    kb_results: dict[str, Any] | None,
    *,
    max_results_per_kb: int,
    model: str | None,
) -> tuple[list[str], int, int, list[str]]:
    """Pack complete ranked hits within one token allowance shared by all KBs."""
    if kb_results is None or not kb_results["results"]:
        return [], kb_results["total_results"] if kb_results is not None else 0, 0, []

    # Preparation may precede model selection. Bound the complete retrieval even in that case.
    window = get_model_context_window(model) if model else None
    remaining = min(MAX_AUTOMATIC_KB_TOKENS, window // 4) if window else MAX_AUTOMATIC_KB_TOKENS
    groups: dict[tuple[str, str], list[str]] = {}
    included = 0
    for hit in kb_results["results"]:
        kb_id, kb_name = hit["kb_id"], hit["kb_name"]
        header = f'<retrieved_knowledge name="{xml_attr(kb_name)}"'
        if kb_id:
            header += f' uuid="{xml_attr(kb_id)}"'
        header += ">"
        key = (kb_id, header)
        lines = groups.get(key, [])
        if len(lines) >= max_results_per_kb:
            continue
        try:
            chunk, document = build_kb_chunk_model_view(hit)
        except ValueError as exc:
            logger.warning(
                "Skipping KB result without a readable chunk",
                event="context_aggregation.kb_result_skipped",
                data={"kb_id": kb_id, **exception_log_data(exc)},
            )
            continue
        result = named_context_block(
            "result",
            chunk.content,
            attrs={
                "index": len(lines) + 1,
                "file": document.file_name,
                "type": "kb",
                "id": chunk.citation_id,
                "chunk_index": chunk.chunk_index,
                "source": chunk.source,
                "section": chunk.section,
            },
        )
        addition = "\n" + result if lines else f"{header}\n{result}\n</retrieved_knowledge>\n\n"
        cost = count_text_tokens(addition)
        if cost > remaining:
            continue
        remaining -= cost
        groups.setdefault(key, []).append(result)
        included += 1

    blocks = ["\n".join([header, *lines, "</retrieved_knowledge>"]) for (_, header), lines in groups.items()]
    return blocks, kb_results["total_results"], included, [kb_id for kb_id, _ in groups]


UNAVAILABLE_REASON_GUIDANCE = (
    "These references could not be loaded. Do not describe them as if you have their contents, "
    "and do not reuse a name for them from earlier in the conversation — say they are unavailable "
    "if it matters to the answer."
)

BUDGET_DROPPED_REASON_GUIDANCE = (
    "These references resolved but their details were omitted for space; "
    "fetch current details with get_mention_context if needed."
)


def _format_unavailable_tag(unavailable: list[UnavailableContextRef]) -> str | None:
    """Render refs the runtime could not load or fit so the model knows what is missing.

    Budget-dropped refs resolved fine and stay fetchable, so they get recovery
    guidance instead of the load-failure "say they are unavailable" wording.
    """
    if not unavailable:
        return None
    lines: list[str] = []
    for guidance, entries in (
        (UNAVAILABLE_REASON_GUIDANCE, [e for e in unavailable if e.reason != "budget"]),
        (BUDGET_DROPPED_REASON_GUIDANCE, [e for e in unavailable if e.reason == "budget"]),
    ):
        if not entries:
            continue
        lines.append(f"<!-- {guidance} -->")
        for entry in entries:
            values = {"system": entry.system, "type": entry.type, "id": entry.id, "reason": entry.reason}
            attrs = " ".join(f'{key}="{xml_attr(value)}"' for key, value in values.items() if value)
            lines.append(f"<context_ref {attrs} />")
    # Every attribute above is escaped; this body contains only server-owned markup.
    body = "\n".join(lines)
    return f"<context_refs_unavailable>\n{body}\n</context_refs_unavailable>"


CONNECTED_SOURCE_PROVENANCE = "connected-source content"
MAX_ENTITY_CHARS = 50_000
ENTITY_HEAD_CHARS = 10_000
ENTITY_TAIL_CHARS = 10_000


def _resolved_mention_attrs(entity: ResolvedMention) -> dict[str, str | None]:
    return {"system": entity.system, "type": entity.type, "id": entity.id, "name": entity.name}


def render_resolved_mention(
    entity: ResolvedMention,
    *,
    max_chars: int = MAX_ENTITY_CHARS,
    head_chars: int = ENTITY_HEAD_CHARS,
    tail_chars: int = ENTITY_TAIL_CHARS,
) -> str:
    """Render one resolved mention as the ``<resolved_mention>`` block every mention path shares."""
    content = _fit_mention_body(entity.content, max_chars if max_chars > 0 else None, head_chars, tail_chars)
    if content is None:
        raise ValueError("Mention content budget cannot fit a truncation notice")
    return named_context_block("resolved_mention", content, attrs=_resolved_mention_attrs(entity))


def _fit_mention_body(content: str, budget: int | None, head_chars: int, tail_chars: int) -> str | None:
    """Fit the serialized text budget while retaining complete source characters."""
    if budget is None or (len(content) <= budget and len(escape_context_body(content)) <= budget):
        return content
    available = budget - len(f"(truncated {len(content)} characters)")
    if available < 0:
        return None

    def take(characters: str, limit: int) -> tuple[str, int]:
        used = 0
        for index, character in enumerate(characters):
            cost = len(escape_context_body(character))
            if used + cost > limit:
                return characters[:index], used
            used += cost
        return characters, used

    head, used = take(content[: max(0, head_chars)], available * 7 // 10)
    tail_chars = min(max(0, tail_chars), len(content) - len(head))
    tail, _ = take(content[-tail_chars:][::-1] if tail_chars else "", available - used)
    return f"{head}(truncated {len(content) - len(head) - len(tail)} characters){tail[::-1]}"


def _format_entity_tags(
    entities: list[ResolvedMention],
    *,
    max_chars: int,
    head_chars: int,
    tail_chars: int,
    max_total_chars: int,
) -> tuple[list[str], list[UnavailableContextRef]]:
    """Render entity blocks. Returns the tags plus any entity dropped for budget."""
    tags: list[str] = []
    dropped: list[UnavailableContextRef] = []
    remaining_total = max_total_chars if max_total_chars > 0 else None
    for index, ent in enumerate(entities):
        attrs = _resolved_mention_attrs(ent)
        budget = max_chars if max_chars > 0 else None
        if remaining_total is not None:
            envelope_size = len(named_context_block("resolved_mention", "", attrs=attrs))
            remaining_body = remaining_total - envelope_size
            budget = min(budget, remaining_body) if budget is not None else remaining_body
        content = _fit_mention_body(ent.content, budget, head_chars, tail_chars)
        if content is None:
            dropped.extend(
                UnavailableContextRef(system=rest.system, type=rest.type, id=rest.id, reason="budget")
                for rest in entities[index:]
            )
            break
        tag = named_context_block("resolved_mention", content, attrs=attrs)
        tags.append(tag)
        if remaining_total is not None:
            remaining_total -= len(tag)
    return tags, dropped


def build_llm_input_with_context_tags(
    *,
    message: str,
    kb_results: dict[str, Any] | None = None,
    attachments: list[AttachedDocument] | None = None,
    entities: list[ResolvedMention] | None = None,
    unavailable: list[UnavailableContextRef] | None = None,
    max_kb_results_per_kb: int = 5,
    model: str | None = None,
    max_document_chars: int = MAX_DOCUMENT_CHARS,
    document_head_chars: int = DOCUMENT_HEAD_CHARS,
    document_tail_chars: int = DOCUMENT_TAIL_CHARS,
    max_entity_chars: int = MAX_ENTITY_CHARS,
    max_entity_total_chars: int = 100_000,
    entity_head_chars: int = ENTITY_HEAD_CHARS,
    entity_tail_chars: int = ENTITY_TAIL_CHARS,
) -> AggregatedInput:
    attachments = attachments or []
    entities = entities or []

    entity_tags, budget_dropped = _format_entity_tags(
        entities,
        max_chars=max_entity_chars,
        max_total_chars=max_entity_total_chars,
        head_chars=entity_head_chars,
        tail_chars=entity_tail_chars,
    )
    unavailable_tag = _format_unavailable_tag([*(unavailable or []), *budget_dropped])

    kb_blocks, kb_total, kb_included, kb_ids = _group_kb_results(
        kb_results,
        max_results_per_kb=max_kb_results_per_kb,
        model=model,
    )

    doc_tags = [
        render_attached_document(
            document,
            max_chars=max_document_chars,
            head_chars=document_head_chars,
            tail_chars=document_tail_chars,
        )
        for document in attachments
    ]

    # Deterministic ordering inside turn_context: mentions -> unavailable -> KB -> documents.
    parts: list[str] = []
    context_parts = [*entity_tags, *([unavailable_tag] if unavailable_tag else []), *kb_blocks, *doc_tags]
    if context_parts:
        connected_source_data = data_provenance_disclosure(
            "\n\n".join(context_parts),
            source=CONNECTED_SOURCE_PROVENANCE,
        )
        parts.append(wrap_turn_context(connected_source_data))
    parts.append(message)

    llm_input = "\n\n".join([p for p in parts if p and str(p).strip()]).strip()

    # Build structured enrichment_data for persistence alongside original user content.
    # This allows the LLM to receive the enriched input while the UI shows only
    # the original user message; on history reconstruction the two are recomposed.
    enrichment: dict[str, Any] = {}
    if kb_total > 0:
        enrichment["kb_results"] = {
            "kb_ids": [kid for kid in kb_ids if kid],
            "total": kb_total,
            "included": kb_included,
        }
    if attachments:
        enrichment["attachments"] = [
            {"file_id": document.file_id, "filename": document.filename, "file_type": document.file_type}
            for document in attachments
        ]
    if entities:
        enrichment["entities"] = [
            {"system": entity.system, "type": entity.type, "id": entity.id, "name": entity.name} for entity in entities
        ]

    return AggregatedInput(
        llm_input=llm_input,
        kb_ids=[kid for kid in kb_ids if kid],
        kb_results_total=kb_total,
        kb_results_included=kb_included,
        file_count=len(attachments),
        entity_count=len(entity_tags),
        enrichment_data=enrichment if enrichment else None,
    )


__all__ = [
    "AggregatedInput",
    "AttachedDocument",
    "DEFERRED_IMAGE_ATTACHMENT_BODY",
    "TURN_INPUT_ENRICHMENT_KEY",
    "build_llm_input_with_context_tags",
    "build_turn_input_artifact",
    "extract_turn_input_content",
    "render_attached_document",
    "replay_turn_content",
]
