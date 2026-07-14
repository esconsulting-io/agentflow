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
from typing import Any

from framework.context.tool_context import get_tools
from framework.knowledge.citation_locator import build_kb_document_locator
from framework.prompts.system_context import wrap_system_context
from framework.prompts.utils import xml_attr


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
    try:
        return "" if value is None else str(value)
    except (ValueError, TypeError, RuntimeError):
        return ""


def build_turn_input_artifact(content: str | list[dict[str, Any]]) -> dict[str, Any]:
    """Build the persisted replay artifact for a model-visible user turn."""
    if isinstance(content, str):
        return {"kind": TURN_INPUT_KIND_TEXT, "content": content}
    if isinstance(content, list) and all(isinstance(part, dict) for part in content):
        return {"kind": TURN_INPUT_KIND_PARTS, "content": content}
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
        return content
    if kind == TURN_INPUT_KIND_PARTS:
        if not isinstance(content, list) or any(not isinstance(part, dict) for part in content):
            raise ValueError("parts turn input must contain a list of content-part objects")
        return content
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


def _get_attachment_text(file_info: dict[str, Any]) -> tuple[str, int | None]:
    metadata = file_info.get("metadata", {}) or {}
    content = file_info.get("content", {}) or {}

    structured = content.get("structured") if isinstance(content, dict) else None
    page_count = None
    if isinstance(structured, dict):
        pc = structured.get("page_count")
        if isinstance(pc, int):
            page_count = pc

    processing = bool(metadata.get("processing", False))
    if processing:
        return _safe_str(metadata.get("summary") or "Processing..."), page_count

    text = _safe_str(content.get("text"))
    if text:
        return text, page_count

    # Fallback to summary if parser didn't produce text.
    return _safe_str(content.get("summary") or metadata.get("summary") or ""), page_count


def _format_document_tag(
    file_info: dict[str, Any],
    *,
    max_chars: int,
    head_chars: int,
    tail_chars: int,
) -> str:
    metadata = file_info.get("metadata", {}) or {}
    filename = _safe_str(metadata.get("original_name") or "unknown")
    file_id = _safe_str(metadata.get("file_id") or "unknown")

    text, page_count = _get_attachment_text(file_info)
    text = _middle_truncate(
        text,
        max_chars=max_chars,
        head_chars=head_chars,
        tail_chars=tail_chars,
    )

    attrs = f'id="{xml_attr(file_id)}" file="{xml_attr(filename)}" type="file"'
    if page_count is not None:
        attrs += f' page_count="{page_count}"'

    hint = f'Use read_file("{file_id}") for full content.'
    body = f"{hint}\n{text}".strip()
    return f"<attached_document {attrs}>\n{body}\n</attached_document>"


def _group_kb_results(
    kb_results: dict[str, Any],
    *,
    max_results_per_kb: int,
    snippet_chars: int,
    available_tools: set[str] | None,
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
        kb_id = _safe_str(r.get("kb_id") or r.get("kb_uuid") or "")
        kb_name = _safe_str(r.get("kb_name") or "Unknown")
        key = (kb_id, kb_name)
        if key not in per_kb:
            per_kb[key] = []
            kb_order.append(key)
        per_kb[key].append(r)

    blocks: list[str] = []
    included = 0
    kb_ids_in_order: list[str] = []
    kb_sources: list[str] = []

    for kb_id, kb_name in kb_order:
        kb_ids_in_order.append(kb_id)
        kb_sources.append(kb_name)
        attrs = f'name="{xml_attr(kb_name)}"'
        if kb_id:
            attrs += f' uuid="{xml_attr(kb_id)}"'

        result_lines: list[str] = []
        for i, r in enumerate(per_kb[(kb_id, kb_name)][:max_results_per_kb], 1):
            chunk = r.get("chunk") or {}
            if not isinstance(chunk, dict):
                continue
            source_file = _safe_str(chunk.get("source_file") or "unknown")
            chunk_index = chunk.get("chunk_index")
            # A display index may be supplied by fusion/pagination and is not
            # sufficient to establish a persisted citation identity.  The
            # serializer owns canonical locator creation; prompt packing only
            # propagates a locator that was already authorized there.
            citation_id = _safe_str(chunk.get("citation_id") or "")
            snippet = _safe_str(chunk.get("content"))
            snippet = _middle_truncate(
                snippet,
                max_chars=snippet_chars,
                head_chars=int(snippet_chars * 0.7),
                tail_chars=int(snippet_chars * 0.3),
            )
            r_attrs = f'index="{i}" file="{xml_attr(source_file)}" type="kb"'
            if citation_id:
                r_attrs += f' id="{xml_attr(citation_id)}"'
            if kb_id:
                r_attrs += f' kb_id="{xml_attr(kb_id)}"'
            chunk_id = _safe_str(chunk.get("id") or "")
            if chunk_id:
                r_attrs += f' chunk_id="{xml_attr(chunk_id)}"'
            if chunk_index is not None:
                r_attrs += f' chunk_index="{xml_attr(chunk_index)}"'
            document_id = _safe_str(chunk.get("document_id") or "")
            source = _safe_str(chunk.get("source") or "")
            if not source and kb_id and document_id:
                source = build_kb_document_locator(kb_id, document_id)
            if document_id:
                r_attrs += f' document_id="{xml_attr(document_id)}"'
            if source:
                r_attrs += f' source="{xml_attr(source)}"'
            result_lines.append(f"<result {r_attrs}>{snippet}</result>")
            included += 1

        hints: list[str] = []
        if available_tools and "retrieval" in available_tools:
            hints.append("Use retrieval(...) to search this knowledge base further.")
        if available_tools and "read_kb_document" in available_tools:
            hints.append("Use read_kb_document(kb://<kb_id>/<document_id>) to fetch a full source document.")
        body = "\n".join([*hints, *result_lines]).strip()
        blocks.append(f"<retrieved_knowledge {attrs}>\n{body}\n</retrieved_knowledge>")

    return blocks, total, included, kb_ids_in_order


def _format_entity_tags(
    entities: list[dict[str, Any]],
    *,
    max_chars: int,
    head_chars: int,
    tail_chars: int,
    max_total_chars: int,
) -> list[str]:
    tags: list[str] = []
    remaining_total = max_total_chars if max_total_chars > 0 else None
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        system = _safe_str(ent.get("system") or "crm")
        ent_type = _safe_str(ent.get("type") or "")
        ent_id = _safe_str(ent.get("id") or "")
        name = _safe_str(ent.get("name") or "")
        content = _safe_str(ent.get("content") or "")

        content = _middle_truncate(
            content,
            max_chars=max_chars,
            head_chars=head_chars,
            tail_chars=tail_chars,
        )

        attrs = f'system="{xml_attr(system)}"'
        if ent_type:
            attrs += f' type="{xml_attr(ent_type)}"'
        if ent_id:
            attrs += f' id="{xml_attr(ent_id)}"'
        if name:
            attrs += f' name="{xml_attr(name)}"'
        prefix = f"<resolved_mention {attrs}>\n"
        suffix = "\n</resolved_mention>"
        if remaining_total is not None:
            content_budget = remaining_total - len(prefix) - len(suffix)
            if content_budget <= 0:
                break
            if len(content) > content_budget:
                content = _middle_truncate(
                    content,
                    max_chars=content_budget,
                    head_chars=min(head_chars, max(0, int(content_budget * 0.7))),
                    tail_chars=min(tail_chars, max(0, int(content_budget * 0.3))),
                )
        tag = f"{prefix}{content}{suffix}"
        tags.append(tag)
        if remaining_total is not None:
            remaining_total -= len(tag)
    return tags


def build_llm_input_with_context_tags(
    *,
    message: str,
    kb_results: dict[str, Any] | None = None,
    file_contents: list[dict[str, Any]] | None = None,
    entities: list[dict[str, Any]] | None = None,
    max_kb_results_per_kb: int = 5,
    kb_snippet_chars: int = 800,
    max_document_chars: int = 50_000,
    document_head_chars: int = 10_000,
    document_tail_chars: int = 10_000,
    max_entity_chars: int = 50_000,
    max_entity_total_chars: int = 100_000,
    entity_head_chars: int = 10_000,
    entity_tail_chars: int = 10_000,
    available_tools: set[str] | None = None,
) -> AggregatedInput:
    file_contents = file_contents or []
    kb_results = kb_results or {}
    entities = entities or []

    entity_tags = _format_entity_tags(
        entities,
        max_chars=max_entity_chars,
        max_total_chars=max_entity_total_chars,
        head_chars=entity_head_chars,
        tail_chars=entity_tail_chars,
    )

    if available_tools is None:
        bound_tools = get_tools()
        available_tools = set(bound_tools) if bound_tools is not None else None

    kb_blocks, kb_total, kb_included, kb_ids = _group_kb_results(
        kb_results,
        max_results_per_kb=max_kb_results_per_kb,
        snippet_chars=kb_snippet_chars,
        available_tools=available_tools,
    )

    doc_tags = [
        _format_document_tag(
            fi,
            max_chars=max_document_chars,
            head_chars=document_head_chars,
            tail_chars=document_tail_chars,
        )
        for fi in file_contents
        if isinstance(fi, dict)
    ]

    # Deterministic ordering inside system_context: mentions -> KB -> documents.
    parts: list[str] = []
    context_parts = [*entity_tags, *kb_blocks, *doc_tags]
    if context_parts:
        parts.append(wrap_system_context("\n\n".join(context_parts)))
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
]
