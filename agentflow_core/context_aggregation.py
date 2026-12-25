"""
Prompt context aggregation utilities.

This module centralizes how we turn:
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

from agentflow_core.context.document_rendering import (
    DOCUMENT_HEAD_CHARS,
    DOCUMENT_TAIL_CHARS,
    MAX_DOCUMENT_CHARS,
    AttachedDocument,
    render_attached_document,
)
from agentflow_core.context.entity_resolvers import ResolvedMention, UnavailableContextRef
from agentflow_core.context.prompt_text import xml_attr
from agentflow_core.context.system_context import (
    data_provenance_disclosure,
    escape_context_body,
    named_context_block,
    wrap_turn_context,
)
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


@dataclass(frozen=True)
class AggregatedInput:
    llm_input: str
    file_count: int
    entity_count: int
    enrichment_data: dict[str, Any] | None = None  # Structured enrichment for DB persistence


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
    attachments: list[AttachedDocument] | None = None,
    entities: list[ResolvedMention] | None = None,
    unavailable: list[UnavailableContextRef] | None = None,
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

    doc_tags = [
        render_attached_document(
            document,
            max_chars=max_document_chars,
            head_chars=document_head_chars,
            tail_chars=document_tail_chars,
        )
        for document in attachments
    ]

    llm_input = message
    context_parts = [*entity_tags, *([unavailable_tag] if unavailable_tag else []), *doc_tags]
    if context_parts:
        connected_source_data = data_provenance_disclosure(
            "\n\n".join(context_parts),
            source=CONNECTED_SOURCE_PROVENANCE,
        )
        prefix = wrap_turn_context(connected_source_data)
        llm_input = f"{prefix}\n\n{message}" if message else prefix

    # Build structured enrichment_data for persistence alongside original user content.
    # This allows the LLM to receive the enriched input while the UI shows only
    # the original user message; on history reconstruction the two are recomposed.
    enrichment: dict[str, Any] = {}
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
        file_count=len(attachments),
        entity_count=len(entity_tags),
        enrichment_data=enrichment if enrichment else None,
    )


__all__ = [
    "AggregatedInput",
    "AttachedDocument",
    "build_llm_input_with_context_tags",
    "render_attached_document",
]
