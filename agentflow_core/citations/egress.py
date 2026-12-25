"""Canonical outward citations from sealed invocation/segment authority.

Live parsers do no I/O. Mapping reads happen once before model dispatch, or in
one batch for already-visible stored parts, and never widen a response's saved
admitted ordinals. A later allocation cannot authorize an earlier guess.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
import json
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.citations.authority import (
    CitationAuthority,
    admitted_citation_authority,
    authority_from_metadata,
    json_text_values,
)
from agentflow_core.citations.handles import (
    CITE_OPENER_PATTERN,
    MAX_CITE_OPENER_CHARS,
    Citation,
    CitationHandleContractError,
    citation_handle_ordinal,
    find_cite_references,
    partial_cite_opener_start,
    referenced_ordinals,
    render_cite_opener,
    render_cite_tag,
)
from agentflow_core.citations.keys import (
    CITATION_AUTHORITY_METADATA_KEY,
    CITATION_CONTENT_FORMAT_KEY,
    CITATION_SOURCE_HINT_KEY,
)
from agentflow_core.citations.source_slots import expand_source_slots
from agentflow_core.citations.store import ConversationHandleKey, load_admitted_citations
from agentflow_core.database.base import ConversationPartData
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment

logger = get_logger()
_REF_ATTRIBUTE = re.compile(r"\sref(?:\s|=|$)")


def _unfinished_reference_start(text: str) -> int | None:
    start = partial_cite_opener_start(text)
    if start is None:
        # Storage must reject an unfinished reserved tag even beyond the live
        # parser's existing buffer limit, rather than persist a private token.
        candidate = text.rfind("<cite")
        if (
            candidate >= 0
            and re.match(r"<cite(?=[\s/>])", text[candidate:])
            and CITE_OPENER_PATTERN.match(text[candidate:]) is None
        ):
            start = candidate
    return start if start is not None and _REF_ATTRIBUTE.search(text[start:]) else None


def _restricted(authority: CitationAuthority, texts: Iterable[str]) -> CitationAuthority:
    requested = {ordinal for text in texts for ordinal in referenced_ordinals(text)}
    return replace(authority, ordinals=tuple(sorted(requested.intersection(authority.ordinals))))


class CitationInvocation:
    """One model request's immutable authority and preloaded canonical mappings.

    This private capability is opaque to generic __dict__ serializers; only its
    compact authority.to_metadata() is deliberately persisted by the turn owner.
    """

    __slots__ = ("authority", "_allowed", "_citations", "_surface", "_pending", "_finished")

    def __init__(
        self,
        authority: CitationAuthority,
        citations: Mapping[ConversationHandleKey, Citation],
        *,
        surface: str,
    ) -> None:
        self.authority = authority
        self._allowed = frozenset(authority.ordinals)
        self._citations = {
            ordinal: citations[(authority.conversation_id, ordinal)]
            for ordinal in authority.ordinals
            if (authority.conversation_id, ordinal) in citations
        }
        self._surface = surface
        self._pending: dict[str, str] = {}
        self._finished: set[str] = set()

    def _violation(self, reason: str, length: int) -> None:
        logger.warning(
            "Citation reference could not be resolved from admitted evidence",
            event="citation.handle.unresolved",
            data={"surface": self._surface, "reason": reason, "reference_length": length},
        )
        safe_increment("citation.handle.unresolved", tags=[f"reason:{reason}", f"surface:{self._surface}"])

    def expand(self, text: str, *, strict: bool = False, final: bool = True) -> str:
        pieces: list[str] = []
        position = 0
        for reference in find_cite_references(text):
            pieces.append(text[position : reference.start])
            position = reference.end
            ordinal = citation_handle_ordinal(reference.handle) if reference.handle is not None else None
            citation = self._citations.get(ordinal) if ordinal is not None and ordinal in self._allowed else None
            if citation is None:
                if strict:
                    raise CitationHandleContractError("Citation reference is not authorized by this model request")
                self._violation(
                    "malformed_reference" if ordinal is None else "unadmitted_or_missing_handle",
                    reference.end - reference.start,
                )
                continue
            pieces.append(render_cite_tag(citation) if reference.self_closing else render_cite_opener(citation))
        remainder = text[position:]
        partial = _unfinished_reference_start(remainder)
        if partial is not None and (final or len(remainder) - partial > MAX_CITE_OPENER_CHARS):
            if strict:
                raise CitationHandleContractError("Incomplete citation reference cannot be stored")
            self._violation("truncated_reference", len(remainder) - partial)
            remainder = remainder[:partial]
        pieces.append(remainder)
        return "".join(pieces)

    def feed(self, channel: str, text: str) -> str:
        if channel in self._finished:
            raise CitationHandleContractError("A completed citation stream cannot accept another provider round")
        combined = self._pending.pop(channel, "") + text
        partial = partial_cite_opener_start(combined)
        if partial is None:
            return self.expand(combined, final=False)
        self._pending[channel] = combined[partial:]
        return self.expand(combined[:partial], final=False)

    def finish(self, channel: str) -> str:
        self._finished.add(channel)
        return self.expand(self._pending.pop(channel, ""), final=True)


def expand_citation_arguments(
    value: Any, invocation: CitationInvocation | None, *, partial: bool = False, strict: bool = True
) -> Any:
    """Copy string leaf values through the reserved citation protocol before effects.

    Keys, scalar types and escaped literal markup are untouched. Partial artifact
    projections withhold an unfinished opener; their source buffer remains owned
    and is parsed again on the next chunk, then strictly on finalization.
    """
    if isinstance(value, str):
        if partial and (start := partial_cite_opener_start(value)) is not None:
            value = value[:start]
        if invocation is None:
            if find_cite_references(value) or _unfinished_reference_start(value) is not None:
                raise CitationHandleContractError("Citation reference requires its issuing model request")
            return value
        return invocation.expand(value, strict=strict)
    if isinstance(value, list):
        return [expand_citation_arguments(item, invocation, partial=partial, strict=strict) for item in value]
    if isinstance(value, dict):
        return {
            key: expand_citation_arguments(item, invocation, partial=partial, strict=strict)
            for key, item in value.items()
        }
    return value


async def prepare_citation_invocation(authority: CitationAuthority, *, surface: str) -> CitationInvocation:
    citations = await load_admitted_citations([authority])
    if any((authority.conversation_id, ordinal) not in citations for ordinal in authority.ordinals):
        raise CitationHandleContractError("Admitted citation evidence could not be loaded before dispatch")
    return CitationInvocation(authority, citations, surface=surface)


async def expand_owned_citation_messages(
    messages: Sequence[dict[str, Any]], *, surface: str, session: AsyncSession | None = None
) -> list[dict[str, Any]]:
    """Canonicalize a copied, already-owned history before durable cross-context use.

    One mapping read covers the complete selected history, before summary chunking.
    A tool's structured citation fields are interpreted only with its trusted hint.
    """
    scopes: dict[int, CitationAuthority] = {}
    for index, message in enumerate(messages):
        hint = message.get(CITATION_SOURCE_HINT_KEY)
        if hint is not None:
            scopes[index] = admitted_citation_authority(
                [message], conversation_id=hint["conversation_id"], call_id=hint["source_call_id"]
            )
    citations = await load_admitted_citations(scopes.values(), session=session)
    result: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        copied = {key: value for key, value in message.items() if key != CITATION_SOURCE_HINT_KEY}
        scope = scopes.get(index)
        content = message.get("content")
        if scope is None:
            if message.get("role") == "assistant":
                copied["content"] = expand_citation_arguments(content, None)
            result.append(copied)
            continue
        invocation = CitationInvocation(scope, citations, surface=surface)
        hint = message[CITATION_SOURCE_HINT_KEY]
        if hint["kind"] == "search" and isinstance(content, str):
            try:
                structured = json.loads(content)
            except json.JSONDecodeError:
                # An evicted search contributes no structured evidence.
                copied["content"] = content
            else:
                expanded = expand_source_slots(
                    structured,
                    source_kind=hint["source_kind"],
                    slot_layout=hint["slot_layout"],
                    expected_slots=hint["slots"],
                    expand=lambda handle, owner=invocation: owner.expand(f'<cite ref="{handle}"/>', strict=True),
                )
                copied["content"] = json.dumps(expanded, ensure_ascii=False)
        elif hint["kind"] == "read" and isinstance(content, str):
            # Only the reader-owned header is a citation slot. Source text is
            # untrusted and may contain literal examples of reserved markup.
            page = json.loads(content)
            if isinstance(page, str) and len(scope.ordinals) == 1:
                handle = f"c{scope.ordinals[0]}"
                prefix = f"**Citation handle:** {handle}\n\n"
                if page.startswith(prefix):
                    page = (
                        "**Citation:** " + invocation.expand(f'<cite ref="{handle}"/>') + "\n\n" + page[len(prefix) :]
                    )
                copied["content"] = json.dumps(page, ensure_ascii=False)
        elif hint.get("content_format") == "json" and isinstance(content, str):
            copied["content"] = json.dumps(
                expand_citation_arguments(json.loads(content), invocation), ensure_ascii=False
            )
        else:
            copied["content"] = expand_citation_arguments(content, invocation)
        result.append(copied)
    return result


async def expand_visible_citation_parts(
    parts: Sequence[ConversationPartData], *, surface: str
) -> list[ConversationPartData]:
    """Expand only previously-authorized text rows selected by the caller's existing access/visibility policy."""
    scopes: dict[int, CitationAuthority] = {}
    structured: dict[int, Any] = {}
    for index, part in enumerate(parts):
        if part.part_type not in {"agent_text", "agent_reasoning"} or not isinstance(part.content, str):
            continue
        try:
            authority = authority_from_metadata(
                part.extra_metadata, conversation_id=part.conversation_id, call_id=part.call_id
            )
            texts: Iterable[str] = [part.content]
            if part.extra_metadata.get(CITATION_CONTENT_FORMAT_KEY) == "json":
                structured[index] = json.loads(part.content)
                texts = json_text_values(structured[index])
            if authority is not None:
                scopes[index] = _restricted(authority, texts)
        except ValueError as exc:
            logger.warning(
                "Stored citation authority is invalid",
                event="citation.authority.invalid",
                data={"surface": surface, "error_type": type(exc).__name__},
            )
            # Corrupt display metadata cannot discard already-owned text.
    try:
        citations = await load_admitted_citations(scopes.values())
    except Exception as exc:  # noqa: BLE001 - display failure cannot discard already-owned text.
        logger.warning(
            "Citation evidence lookup failed for visible text",
            event="citation.handle.lookup_failed",
            data={"surface": surface, "error_type": type(exc).__name__},
            exc_info=True,
        )
        citations = {}
    result: list[ConversationPartData] = []
    for index, part in enumerate(parts):
        metadata = {
            key: value
            for key, value in part.extra_metadata.items()
            if key not in {CITATION_AUTHORITY_METADATA_KEY, CITATION_SOURCE_HINT_KEY, CITATION_CONTENT_FORMAT_KEY}
        }
        updates: dict[str, Any] = {"extra_metadata": metadata}
        if part.part_type in {"agent_text", "agent_reasoning"} and isinstance(part.content, str):
            scope = scopes.get(index)
            if scope is None:
                scope = CitationAuthority(
                    part.conversation_id, part.call_id if part.call_id is not None else part.id, (), ()
                )
            invocation = CitationInvocation(scope, citations, surface=surface)
            if index in structured:
                updates["content"] = json.dumps(
                    expand_citation_arguments(structured[index], invocation, strict=False), ensure_ascii=False
                )
            else:
                updates["content"] = invocation.expand(part.content)
        result.append(part.model_copy(update=updates))
    return result
