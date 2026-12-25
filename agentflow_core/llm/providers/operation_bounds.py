"""Certified input-quantity bounds for provider operations billed outside chat."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from agentflow_core.budget.funder_authority import AuthorityUnavailable


@dataclass(frozen=True)
class OperationQuantityBound:
    meter: str
    unit: str
    count: Callable[[Mapping[str, Any]], int]


def _xai_tts_characters(request_params: Mapping[str, Any]) -> int:
    """Bound xAI's input-character charge with the submitted UTF-8 byte count.

    Bytes cover code points, UTF-16 units and grapheme clusters without guessing
    a provider's Unicode counting convention. Output duration adds no meter:
    https://docs.x.ai/developers/models/text-to-speech
    """
    text = request_params.get("text")
    if not isinstance(text, str) or not text:
        raise AuthorityUnavailable("TTS admission requires non-empty text")
    try:
        count = len(text.encode("utf-8"))
    except UnicodeError as exc:
        raise AuthorityUnavailable("TTS admission requires valid UTF-8 text") from exc
    return count


def _cohere_search_units(request_params: Mapping[str, Any]) -> int:
    """Bound Cohere search units, including automatic splitting of long documents.

    Cohere prices one search per 100 chunks of at most 500 query/document
    tokens (https://cohere.com/pricing). UTF-8 bytes conservatively bound text
    tokens; repeating the query in each chunk must also fit that allowance.
    A long query uses the conservative one-byte-per-chunk bound.
    This reserves a ceiling; settlement requires the provider's search units.
    """
    query, documents = request_params.get("query"), request_params.get("documents")
    if not isinstance(query, str) or not query or not isinstance(documents, list) or not 1 <= len(documents) <= 1000:
        raise AuthorityUnavailable("Rerank admission requires a query and a bounded document collection")
    if any(not isinstance(document, str) or not document for document in documents):
        raise AuthorityUnavailable("Rerank admission requires non-empty text documents")
    try:
        capacity = max(1, 500 - len(query.encode("utf-8")))
        chunks = sum(max(1, (len(document.encode("utf-8")) + capacity - 1) // capacity) for document in documents)
    except UnicodeError as exc:
        raise AuthorityUnavailable("Rerank admission requires valid UTF-8 text") from exc
    return (chunks + 99) // 100


# The xAI bound is certified only for its reviewed TTS model. Cohere documents the
# search-unit bound for its rerank operation independently of the model revision.
_XAI_TTS = OperationQuantityBound("input_characters", "character", _xai_tts_characters)
_COHERE_RERANK = OperationQuantityBound("search_queries", "query", _cohere_search_units)


def operation_quantity_bound(provider: str, model: str, operation: str) -> OperationQuantityBound:
    if (provider, model, operation) == ("xai", "xai/tts", "tts"):
        return _XAI_TTS
    if (provider, operation) == ("cohere", "rerank"):
        return _COHERE_RERANK
    raise AuthorityUnavailable("This provider operation has no certified admission bound")
