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
import re
from typing import Any

import litellm

from framework.attachments.policy import MAX_ATTACHMENT_CONTEXT_TOKENS
from framework.knowledge.kb_search_model_view import build_kb_chunk_model_view
from framework.logging.enhanced_logger import get_logger
from framework.prompts.system_context import (
    data_provenance_disclosure,
    escape_context_body,
    named_context_block,
    wrap_turn_context,
)
from framework.prompts.utils import xml_attr

logger = get_logger()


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


def _safe_str(value: Any) -> str:
    return "" if value is None else str(value)


def build_turn_input_artifact(content: str | list[dict[str, Any]]) -> dict[str, Any]:
    """Build the persisted replay artifact for a model-visible user turn."""
    if isinstance(content, str):
        return {"kind": TURN_INPUT_KIND_TEXT, "content": _strip_attachment_payloads(content)}
    if isinstance(content, list) and all(isinstance(part, dict) for part in content):
        return {"kind": TURN_INPUT_KIND_PARTS, "content": _strip_attachment_payloads(content)}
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
        return _strip_attachment_payloads(content)
    if kind == TURN_INPUT_KIND_PARTS:
        if not isinstance(content, list) or any(not isinstance(part, dict) for part in content):
            raise ValueError("parts turn input must contain a list of content-part objects")
        return _strip_attachment_payloads(content)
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
    "The original attachment is still available; use read_attachment with this attachment UUID and its "
    "continuation cursor."
)

_ATTACHED_DOCUMENT_TAG_RE = re.compile(
    r'(?P<open><attached_document\b(?=[^>]*\bid="[^"]+")(?=[^>]*\bfile="[^"]+")'
    r'(?=[^>]*\btype="file")(?P<attrs>[^>]*)>)(?P<body>.*?)(?P<close></attached_document>)',
    re.DOTALL,
)
_TURN_CONTEXT_RE = re.compile(r"<turn_context\b[^>]*>.*?</turn_context>", re.DOTALL)
_ATTACHMENT_STATUS_RE = re.compile(r'\sstatus="[^"]*"')


def _defer_document_tag(match: re.Match[str]) -> str:
    """Replace one document body while retaining its UUID/title manifest."""
    attrs = match.group("attrs")
    attrs = _ATTACHMENT_STATUS_RE.sub(' status="deferred"', attrs, count=1)
    if 'status="deferred"' not in attrs:
        attrs = f'{attrs} status="deferred"'
    return f"<attached_document{attrs}>{DEFERRED_ATTACHMENT_BODY}</attached_document>"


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


def _strip_attachment_payloads(content: str | list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    """Keep attachment manifests in history without persisting file payloads."""
    if isinstance(content, str):
        stripped = content
        while True:
            stripped, changed = defer_next_attached_document(stripped)
            if not changed:
                return stripped

    stripped_parts = [part for part in content if part.get("type") != "image_url"]
    while True:
        updated, changed = defer_next_attached_document(stripped_parts)
        if not changed:
            return updated
        stripped_parts = updated


def _get_attachment_text(file_info: dict[str, Any]) -> tuple[str, int | None]:
    metadata = file_info.get("metadata", {}) or {}
    content = file_info.get("content", {}) or {}

    structured = content.get("structured") if isinstance(content, dict) else None
    page_count = None
    if isinstance(structured, dict):
        pc = structured.get("page_count")
        if isinstance(pc, int):
            page_count = pc

    text = _safe_str(content.get("text"))
    if text:
        return text, page_count

    # Fallback to summary if parser didn't produce text.
    return _safe_str(content.get("summary") or metadata.get("summary") or ""), page_count


MAX_DOCUMENT_CHARS = 200_000
DOCUMENT_HEAD_CHARS = 100_000
DOCUMENT_TAIL_CHARS = 100_000


def render_attached_document(
    file_info: dict[str, Any],
    *,
    max_chars: int = MAX_DOCUMENT_CHARS,
    head_chars: int = DOCUMENT_HEAD_CHARS,
    tail_chars: int = DOCUMENT_TAIL_CHARS,
) -> str:
    """Render one uploaded attachment as the ``<attached_document>`` block every attachment path shares."""
    metadata = file_info.get("metadata", {}) or {}
    filename = _safe_str(metadata.get("original_name") or "unknown")
    file_id = _safe_str(metadata.get("file_id") or "unknown")

    processing_status = metadata.get("processing_status") or (
        "processing" if metadata.get("processing", False) else "ready"
    )
    if processing_status != "ready":
        # A still-processing attachment has no extracted content; a marker plus
        # a recovery sentence keeps the placeholder from reading as the body.
        status = _safe_str(processing_status or "processing")
        body = _safe_str(
            metadata.get("processing_error")
            or (
                PROCESSING_ATTACHMENT_BODY
                if status == "processing"
                else "Content is unavailable; use read_attachment with this attachment UUID."
            )
        )
        return named_context_block(
            "attached_document",
            body,
            attrs={"id": file_id, "file": filename, "type": "file", "status": status},
        )

    text, page_count = _get_attachment_text(file_info)
    text = escape_context_body(text)
    source_was_truncated = bool(metadata.get("content_preview_truncated", False))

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
                "Use read_attachment with this UUID and its continuation cursor for the complete original.]"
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
            return litellm.token_counter(text=tag) <= MAX_ATTACHMENT_CONTEXT_TOKENS
        except Exception:  # noqa: BLE001 - byte bound is a safe upper bound when tokenizer lookup fails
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
    kb_results: dict[str, Any],
    *,
    max_results_per_kb: int,
    snippet_chars: int,
) -> tuple[list[str], int, int, list[str]]:
    """
    Return:
      (kb_tag_blocks, total_results, included_results, kb_ids_in_order)
    """
    results = (kb_results or {}).get("results") or []
    total = int((kb_results or {}).get("total_results") or 0)

    # Preserve first-seen order of KBs as they appear in results.
    kb_order: list[tuple[str, str]] = []  # (kb_id, kb_name)
    per_kb: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for r in results:
        if not isinstance(r, dict):
            continue
        kb_id = _safe_str(r.get("kb_id") or "")
        kb_name = _safe_str(r.get("kb_name") or "Unknown")
        key = (kb_id, kb_name)
        if key not in per_kb:
            per_kb[key] = []
            kb_order.append(key)
        per_kb[key].append(r)

    blocks: list[str] = []
    included = 0
    kb_ids_in_order: list[str] = []

    for kb_id, kb_name in kb_order:
        kb_ids_in_order.append(kb_id)
        result_lines: list[str] = []
        index = 0
        for r in per_kb[(kb_id, kb_name)][:max_results_per_kb]:
            try:
                chunk_view, document_view = build_kb_chunk_model_view(r)
            except ValueError as exc:
                # A hit with no readable chunk text has nothing to show; it
                # must not fail the turn it was retrieved for.
                logger.warning(
                    f"Skipping KB result without a readable chunk: {exc}",
                    event="context_aggregation.kb_result_skipped",
                    data={"kb_id": kb_id},
                )
                continue
            index += 1
            snippet = escape_context_body(chunk_view.content)
            snippet = _middle_truncate(
                snippet,
                max_chars=snippet_chars,
                head_chars=int(snippet_chars * 0.7),
                tail_chars=int(snippet_chars * 0.3),
            )
            result_lines.append(
                named_context_block(
                    "result",
                    snippet,
                    attrs={
                        "index": index,
                        "file": document_view.file_name,
                        "type": "kb",
                        "id": chunk_view.citation_id,
                        "chunk_index": chunk_view.chunk_index,
                        "source": chunk_view.source,
                        "section": chunk_view.section,
                    },
                )
            )
            included += 1

        attrs = f'name="{xml_attr(kb_name)}"'
        if kb_id:
            attrs += f' uuid="{xml_attr(kb_id)}"'
        results_body = "\n".join(result_lines)
        blocks.append(f"<retrieved_knowledge {attrs}>\n{results_body}\n</retrieved_knowledge>")

    return blocks, total, included, kb_ids_in_order


UNAVAILABLE_REASON_GUIDANCE = (
    "These references could not be loaded. Do not describe them as if you have their contents, "
    "and do not reuse a name for them from earlier in the conversation — say they are unavailable "
    "if it matters to the answer."
)

BUDGET_DROPPED_REASON_GUIDANCE = (
    "These references resolved but their details were omitted for space; "
    "fetch current details with get_mention_context if needed."
)


def _format_unavailable_tag(unavailable: list[dict[str, str]]) -> str | None:
    """Render refs the runtime could not load or fit so the model knows what is missing.

    Budget-dropped refs resolved fine and stay fetchable, so they get recovery
    guidance instead of the load-failure "say they are unavailable" wording.
    """
    if not unavailable:
        return None
    lines: list[str] = []
    for guidance, entries in (
        (UNAVAILABLE_REASON_GUIDANCE, [e for e in unavailable if e.get("reason") != "budget"]),
        (BUDGET_DROPPED_REASON_GUIDANCE, [e for e in unavailable if e.get("reason") == "budget"]),
    ):
        if not entries:
            continue
        lines.append(f"<!-- {guidance} -->")
        for entry in entries:
            attrs = " ".join(
                f'{key}="{xml_attr(_safe_str(entry.get(key) or ""))}"'
                for key in ("system", "type", "id", "reason")
                if entry.get(key)
            )
            lines.append(f"<context_ref {attrs} />")
    return named_context_block("context_refs_unavailable", "\n".join(lines))


CONNECTED_SOURCE_PROVENANCE = "connected-source content"
MAX_ENTITY_CHARS = 50_000
ENTITY_HEAD_CHARS = 10_000
ENTITY_TAIL_CHARS = 10_000


def _resolved_mention_attrs(entity: dict[str, Any]) -> dict[str, str | None]:
    return {
        "system": _safe_str(entity.get("system") or "crm"),
        "type": _safe_str(entity.get("type") or "") or None,
        "id": _safe_str(entity.get("id") or "") or None,
        "name": _safe_str(entity.get("name") or "") or None,
    }


def _resolved_mention_content(entity: dict[str, Any], *, max_chars: int, head_chars: int, tail_chars: int) -> str:
    return _middle_truncate(
        escape_context_body(_safe_str(entity.get("content") or "")),
        max_chars=max_chars,
        head_chars=head_chars,
        tail_chars=tail_chars,
    )


def render_resolved_mention(
    entity: dict[str, Any],
    *,
    max_chars: int = MAX_ENTITY_CHARS,
    head_chars: int = ENTITY_HEAD_CHARS,
    tail_chars: int = ENTITY_TAIL_CHARS,
) -> str:
    """Render one resolved mention as the ``<resolved_mention>`` block every mention path shares."""
    return named_context_block(
        "resolved_mention",
        _resolved_mention_content(entity, max_chars=max_chars, head_chars=head_chars, tail_chars=tail_chars),
        attrs=_resolved_mention_attrs(entity),
    )


def _format_entity_tags(
    entities: list[dict[str, Any]],
    *,
    max_chars: int,
    head_chars: int,
    tail_chars: int,
    max_total_chars: int,
) -> tuple[list[str], list[dict[str, str]]]:
    """Render entity blocks. Returns the tags plus any entity dropped for budget."""
    tags: list[str] = []
    dropped: list[dict[str, str]] = []
    remaining_total = max_total_chars if max_total_chars > 0 else None
    for index, ent in enumerate(entities):
        if not isinstance(ent, dict):
            continue
        content = _resolved_mention_content(ent, max_chars=max_chars, head_chars=head_chars, tail_chars=tail_chars)
        attrs = _resolved_mention_attrs(ent)
        prefix = named_context_block("resolved_mention", "", attrs=attrs).split("\n", 1)[0] + "\n"
        suffix = "\n</resolved_mention>"
        if remaining_total is not None:
            content_budget = remaining_total - len(prefix) - len(suffix)
            if content_budget <= 0:
                # Out of budget. Report the remainder instead of dropping it silently.
                dropped.extend(
                    {
                        "system": _safe_str(rest.get("system") or ""),
                        "type": _safe_str(rest.get("type") or ""),
                        "id": _safe_str(rest.get("id") or ""),
                        "reason": "budget",
                    }
                    for rest in entities[index:]
                    if isinstance(rest, dict)
                )
                break
            if len(content) > content_budget:
                content = _middle_truncate(
                    content,
                    max_chars=content_budget,
                    head_chars=min(head_chars, max(0, int(content_budget * 0.7))),
                    tail_chars=min(tail_chars, max(0, int(content_budget * 0.3))),
                )
        tag = named_context_block("resolved_mention", content, attrs=attrs)
        tags.append(tag)
        if remaining_total is not None:
            remaining_total -= len(tag)
    return tags, dropped


def build_llm_input_with_context_tags(
    *,
    message: str,
    kb_results: dict[str, Any] | None = None,
    file_contents: list[dict[str, Any]] | None = None,
    entities: list[dict[str, Any]] | None = None,
    unavailable: list[dict[str, str]] | None = None,
    max_kb_results_per_kb: int = 5,
    kb_snippet_chars: int = 800,
    max_document_chars: int = MAX_DOCUMENT_CHARS,
    document_head_chars: int = DOCUMENT_HEAD_CHARS,
    document_tail_chars: int = DOCUMENT_TAIL_CHARS,
    max_entity_chars: int = MAX_ENTITY_CHARS,
    max_entity_total_chars: int = 100_000,
    entity_head_chars: int = ENTITY_HEAD_CHARS,
    entity_tail_chars: int = ENTITY_TAIL_CHARS,
) -> AggregatedInput:
    file_contents = file_contents or []
    kb_results = kb_results or {}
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
        snippet_chars=kb_snippet_chars,
    )

    doc_tags = [
        render_attached_document(
            fi,
            max_chars=max_document_chars,
            head_chars=document_head_chars,
            tail_chars=document_tail_chars,
        )
        for fi in file_contents
        if isinstance(fi, dict)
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
    if kb_results and kb_total > 0:
        enrichment["kb_results"] = {
            "kb_ids": [kid for kid in kb_ids if kid],
            "total": kb_total,
            "included": kb_included,
        }
    if file_contents:
        enrichment["attachments"] = [
            {
                "file_id": (fi.get("metadata", {}) or {}).get("file_id"),
                "filename": (fi.get("metadata", {}) or {}).get("original_name"),
                "file_type": (fi.get("metadata", {}) or {}).get("file_type"),
            }
            for fi in file_contents
            if isinstance(fi, dict)
        ]
    if entities:
        enrichment["entities"] = [
            {
                "system": _safe_str(e.get("system") or "crm"),
                "type": _safe_str(e.get("type") or ""),
                "id": _safe_str(e.get("id") or ""),
                "name": _safe_str(e.get("name") or ""),
            }
            for e in entities
            if isinstance(e, dict)
        ]

    return AggregatedInput(
        llm_input=llm_input,
        kb_ids=[kid for kid in kb_ids if kid],
        kb_results_total=kb_total,
        kb_results_included=kb_included,
        file_count=len(file_contents),
        entity_count=len(entity_tags),
        enrichment_data=enrichment if enrichment else None,
    )


__all__ = [
    "AggregatedInput",
    "TURN_INPUT_ENRICHMENT_KEY",
    "build_llm_input_with_context_tags",
    "build_turn_input_artifact",
    "extract_turn_input_content",
    "render_attached_document",
]
