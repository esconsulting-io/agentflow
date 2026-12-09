"""Invocation-scoped citation evidence, derived from owned admitted inputs.

The conversation-wide allocator is identity storage, never disclosure authority.
Only a server-owned search result, authorized reader page or previously authorized assistant segment
can supply a source hint. User text and generated guesses cannot create one.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal

from framework.citations.handles import MAX_CITATION_ORDINAL, citation_handle_ordinal, referenced_ordinals
from framework.citations.keys import CITATION_AUTHORITY_METADATA_KEY, CITATION_SOURCE_HINT_KEY
from framework.citations.source_slots import citation_source_slots, search_source_kind
from framework.utils.validation import is_exact_str


def validate_exact_id(value: Any) -> str:
    """Return ``value`` if it is a non-empty string with no surrounding whitespace; raise otherwise."""
    if not is_exact_str(value):
        raise ValueError("Citation provenance requires an exact identifier")
    return value


def _ordinals(values: Any) -> tuple[int, ...]:
    if not isinstance(values, (list, tuple)) or any(
        type(value) is not int or not 1 <= value <= MAX_CITATION_ORDINAL for value in values
    ):
        raise ValueError("Citation authority requires positive integer ordinals")
    if list(values) != sorted(set(values)):
        raise ValueError("Citation authority ordinals must be unique and ordered")
    return tuple(values)


@dataclass(frozen=True, slots=True)
class CitationAuthority:
    conversation_id: str
    call_id: str
    ordinals: tuple[int, ...]
    source_calls: tuple[str, ...]

    def to_metadata(self) -> dict[str, Any]:
        return {
            "version": 1,
            "call_id": self.call_id,
            "ordinals": list(self.ordinals),
            "source_calls": list(self.source_calls),
        }


def authority_from_metadata(
    metadata: Mapping[str, Any] | None, *, conversation_id: str, call_id: str | None
) -> CitationAuthority | None:
    if metadata is None:
        return None
    value = metadata.get(CITATION_AUTHORITY_METADATA_KEY)
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"version", "call_id", "ordinals", "source_calls"}:
        raise ValueError("Invalid stored citation authority")
    if type(value["version"]) is not int or value["version"] != 1 or value["call_id"] != call_id:
        raise ValueError("Citation authority does not belong to this response")
    sources = value["source_calls"]
    if not isinstance(sources, list):
        raise ValueError("Invalid citation source provenance")
    for source in sources:
        validate_exact_id(source)
    if sources != sorted(set(sources)):
        raise ValueError("Citation source calls must be unique and ordered")
    return CitationAuthority(
        validate_exact_id(conversation_id), validate_exact_id(call_id), _ordinals(value["ordinals"]), tuple(sources)
    )


def search_source_hint(
    result: Any,
    *,
    tool_name: str | None,
    conversation_id: str,
    source_call_id: str,
    slot_layout: Literal["natural", "model"] = "model",
) -> dict[str, Any] | None:
    """Only named canonical producer slots create evidence, never nested metadata."""
    source_kind = search_source_kind(tool_name, result)
    if source_kind is None:
        return None
    ordinals = {
        citation_handle_ordinal(handle)
        for _path, handle in citation_source_slots(result, source_kind=source_kind, slot_layout="natural")
    }
    if not ordinals:
        return None
    # Reuse the exact projection owner before central fitting; never derive
    # provenance from a fitted value that may have changed a short identifier.
    from framework.tools.result_serialization import (  # noqa: PLC0415  # LAYER-1: cycle via framework.tools.result_serialization
        model_visible_tool_result,
    )

    projection = model_visible_tool_result(result, tool_name=tool_name) if slot_layout == "model" else result
    slots = [
        {"path": list(path), "ordinal": citation_handle_ordinal(handle)}
        for path, handle in citation_source_slots(projection, source_kind=source_kind, slot_layout=slot_layout)
    ]
    if any(slot["ordinal"] not in ordinals for slot in slots):
        raise ValueError("Citation projection introduced a source not owned by its producer")
    return {
        "conversation_id": validate_exact_id(conversation_id),
        "source_call_id": validate_exact_id(source_call_id),
        "kind": "search",
        "source_kind": source_kind,
        "slot_layout": slot_layout,
        "slots": slots,
        "ordinals": sorted(ordinals),
    }


def response_source_hint(authority: CitationAuthority, *, content_format: str = "text") -> dict[str, Any]:
    if content_format not in {"text", "json"}:
        raise ValueError("Invalid owned citation response format")
    return {
        "conversation_id": authority.conversation_id,
        "source_call_id": authority.call_id,
        "kind": "response",
        "content_format": content_format,
        "ordinals": list(authority.ordinals),
    }


class CitationSourceResult(dict[str, Any]):
    """Natural JSON object with private, executor-owned provenance, never a wire key."""

    def __init__(self, value: Mapping[str, Any], source_hint: dict[str, Any]) -> None:
        super().__init__(value)
        self.source_hint = source_hint


class CitationSourceText(str):
    """A reader's natural text page with private admission evidence."""

    source_hint: dict[str, Any]

    def __new__(cls, value: str, source_hint: dict[str, Any]):
        instance = super().__new__(cls, value)
        instance.source_hint = source_hint
        return instance


def tool_source_hint(
    result: Any, *, tool_name: str | None, conversation_id: str, source_call_id: str
) -> dict[str, Any] | None:
    if isinstance(result, (CitationSourceResult, CitationSourceText)):
        hint = result.source_hint
        if hint["conversation_id"] != conversation_id or hint["source_call_id"] != source_call_id:
            raise ValueError("Cached citation evidence belongs to another tool invocation")
        return hint
    return search_source_hint(
        result, tool_name=tool_name, conversation_id=conversation_id, source_call_id=source_call_id
    )


def _text_parts(content: Any) -> Iterable[str]:
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                yield block["text"]


def json_text_values(value: Any) -> Iterable[str]:
    """JSON string leaves, excluding structural keys and non-string scalar values."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from json_text_values(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from json_text_values(item)


def admitted_citation_authority(
    messages: Sequence[Mapping[str, Any]], *, conversation_id: str, call_id: str
) -> CitationAuthority:
    """Snapshot only trusted source fields that survived actual model-input fitting."""
    admitted: set[int] = set()
    source_calls: set[str] = set()
    for message in messages:
        hint = message.get(CITATION_SOURCE_HINT_KEY)
        if hint is None:
            continue
        if not isinstance(hint, dict):
            raise ValueError("Invalid internal citation source hint")
        expected_keys = {"conversation_id", "source_call_id", "kind", "ordinals"}
        if hint.get("kind") == "response":
            expected_keys.add("content_format")
        elif hint.get("kind") == "read":
            expected_keys.update({"content_format", "sha256"})
        elif hint.get("kind") == "search":
            expected_keys.update({"source_kind", "slot_layout", "slots"})
        if set(hint) != expected_keys:
            raise ValueError("Invalid internal citation source hint")
        if hint["conversation_id"] != conversation_id:
            raise ValueError("Citation source belongs to a different conversation")
        kind: Literal["search", "response", "read"] = hint["kind"]
        if (message.get("role"), kind) not in {("tool", "search"), ("tool", "read"), ("assistant", "response")}:
            raise ValueError("Citation source is not an owned model input")
        source_call = validate_exact_id(hint["source_call_id"])
        if message.get("role") == "tool" and message.get("tool_call_id") != source_call:
            raise ValueError("Citation source does not belong to this tool response")
        allowed = frozenset(_ordinals(hint["ordinals"]))
        visible: set[int] = set()
        for text in _text_parts(message.get("content")):
            if kind == "read":
                if hint["content_format"] != "json":
                    raise ValueError("Invalid owned reader content format")
                try:
                    page = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(page, str) and hashlib.sha256(page.encode("utf-8")).hexdigest() == hint["sha256"]:
                    visible.update(allowed)
            elif kind == "search":
                # Search projections and the central truncation preview are JSON.
                try:
                    structured = json.loads(text)
                except json.JSONDecodeError:
                    # Existing eviction stubs replace whole tool bodies with plain text.
                    continue
                visible.update(
                    citation_handle_ordinal(handle)
                    for _path, handle in citation_source_slots(
                        structured,
                        source_kind=hint["source_kind"],
                        slot_layout=hint["slot_layout"],
                        expected_slots=hint["slots"],
                    )
                )
            else:
                content_format = hint["content_format"]
                if content_format not in {"text", "json"}:
                    raise ValueError("Invalid internal citation response format")
                if content_format == "json":
                    try:
                        response_texts = json_text_values(json.loads(text))
                    except json.JSONDecodeError:
                        continue  # An incomplete fitted projection admits no JSON references.
                else:
                    response_texts = [text]
                for response_text in response_texts:
                    visible.update(referenced_ordinals(response_text))
        actual = allowed.intersection(visible)
        if actual:
            admitted.update(actual)
            source_calls.add(source_call)
    return CitationAuthority(
        validate_exact_id(conversation_id),
        validate_exact_id(call_id),
        tuple(sorted(admitted)),
        tuple(sorted(source_calls)),
    )
