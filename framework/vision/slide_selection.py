"""Local question-to-slide ranking; no classifier or caption-model call."""

from collections import Counter
from collections.abc import Mapping, Sequence
import json
import math
from pathlib import Path
import re
from typing import Any

from framework.agents.hydration_retention import counts_as_user_turn
from framework.document_parsing.slide_archive import SlideEvidence
from framework.knowledge.kb_search_model_view import build_kb_chunk_model_view
from framework.tools.result_bounding import TRUNCATED_TOOL_RESULT_TYPE
from framework.vision.content_parts import extract_text_from_content
from framework.vision.slide_context import MAX_AUTOMATIC_SOURCES, AutomaticSlideContext


def _terms(text: str) -> Counter[str]:
    return Counter(re.findall(r"[^\W_]{3,}", text.casefold()))


def _scores(query: str, documents: list[Counter[str]]) -> list[float]:
    """BM25 with corpus-local inverse frequency, so repeated notes do not dominate."""
    terms = _terms(query)
    lengths = [sum(document.values()) for document in documents]
    average = sum(lengths) / len(documents) or 1
    result = [0.0] * len(documents)
    for term in terms:
        frequency = sum(term in document for document in documents)
        weight = math.log(1 + (len(documents) - frequency + 0.5) / (frequency + 0.5))
        for index, document in enumerate(documents):
            count = document[term]
            result[index] += weight * count * 2.2 / (count + 1.2 * (0.25 + 0.75 * lengths[index] / average))
    return result


def build_automatic_slide_context(
    query: str, file_contents: list[dict[str, Any]], kb_results: dict[str, Any] | None
) -> AutomaticSlideContext | None:
    """Use authorized attachment objects and canonical retrieved sources, never prompt tags."""
    candidates: dict[str, str] = {}
    for file in file_contents:
        metadata = file["metadata"]
        if (
            Path(metadata["original_name"]).suffix.lower() == ".pptx"
            and metadata.get("processing_status", "ready") == "ready"
        ):
            candidates[metadata["file_id"]] = file["content"].get("text", "")
    for result in kb_results.get("results", []) if kb_results is not None else []:
        try:
            chunk, document = build_kb_chunk_model_view(result)
        except ValueError:
            continue  # Unreadable chunks are also excluded by the canonical KB model view.
        if (
            document.file_name
            and Path(document.file_name).suffix.lower() == ".pptx"
            and chunk.source
            and chunk.source.startswith("kb://")
        ):
            candidates[chunk.source] = candidates.get(chunk.source, "") + "\n" + chunk.content
    if not candidates:
        return None
    sources = list(candidates)
    scores = _scores(query, [_terms(candidates[source]) for source in sources])
    ordered = sorted(range(len(sources)), key=lambda index: -scores[index])
    return AutomaticSlideContext(
        query=query,
        sources=[sources[index] for index in ordered[:MAX_AUTOMATIC_SOURCES]],
        omitted_sources=max(0, len(sources) - MAX_AUTOMATIC_SOURCES),
    )


def relevant_slides(query: str, slides: list[SlideEvidence], *, limit: int) -> list[int]:
    if len(slides) <= limit:
        return [slide.number for slide in slides]
    documents = [_terms(slide.native_text + "\n" + slide.ocr_text) for slide in slides]
    selected: list[int] = []
    for number in re.findall(r"\b(?:physical\s+)?slides?\s+(\d+)\b", query, flags=re.IGNORECASE):
        value = int(number)
        if 1 <= value <= len(slides) and value not in selected:
            selected.append(value)
    # OCR cannot rank a diagram whose labels it missed. Reserve a small share
    # for slides with no native body beyond image placeholders, rather than
    # treating poor extraction as evidence that the slide is irrelevant.
    overall = _scores(query, documents)
    image_only = []
    for slide in slides:
        body = slide.native_text.split("[Speaker Notes:", 1)[0]
        body = re.sub(r"=== SLIDE [^\n]* ===|\[Image:[^\]]+\]", "", body)
        if "[Image:" in slide.native_text and not body.strip():
            image_only.append(slide.number)
    for number in sorted(image_only, key=lambda number: -overall[number - 1])[:2]:
        if number not in selected:
            selected.append(number)
    questions = re.findall(r"^\s*\d+[.)]\s+(.+)$", query, flags=re.MULTILINE) or [query]
    normalized = [
        re.sub(r"\W+", " ", slide.native_text.casefold() + " " + slide.ocr_text.casefold()) for slide in slides
    ]
    # Cover separate questions before filling the remaining budget by overall relevance.
    for question in questions:
        scores = _scores(question, documents)
        quoted = [re.sub(r"\W+", " ", phrase.casefold()) for phrase in re.findall(r'[“"]([^”"]+)[”"]', question)]
        exact = [sum(phrase in text for phrase in quoted) for text in normalized]
        best = max(range(len(slides)), key=lambda index: (exact[index], scores[index]))
        if scores[best] > 0 and best + 1 not in selected:
            selected.append(best + 1)
    for index in sorted(range(len(slides)), key=lambda index: -overall[index]):
        if index + 1 not in selected:
            selected.append(index + 1)
    return selected[:limit]


def retrieved_slide_context(
    messages: Sequence[Mapping[str, Any]], initial: AutomaticSlideContext | None
) -> AutomaticSlideContext | None:
    """Include real retrieval tool results from this turn, never user-supplied source tags."""
    start = next(
        (index for index in reversed(range(len(messages))) if counts_as_user_turn(dict(messages[index]))), None
    )
    if start is None:
        return initial
    sources: list[str] = []
    for message in messages[start + 1 :]:
        if message.get("role") != "tool" or message.get("name") != "retrieval":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        try:
            result = json.loads(content)
        except json.JSONDecodeError:
            continue
        if not isinstance(result, dict):
            continue
        if result.get("tool_result_type") == TRUNCATED_TOOL_RESULT_TYPE:
            result = result["preview"]
        documents = result.get("documents", {})
        for passage in result.get("results", []):
            source = passage.get("source")
            document = documents.get(source, {})
            filename = document.get("file_name")
            if (
                isinstance(source, str)
                and source.startswith("kb://")
                and isinstance(filename, str)
                and Path(filename).suffix.lower() == ".pptx"
                and source not in sources
            ):
                sources.append(source)
    if not sources:
        return initial
    if initial is not None:
        sources.extend(source for source in initial.sources if source not in sources)
        query = initial.query
    else:
        query = extract_text_from_content(messages[start].get("content"))
        query = re.sub(r"<turn_context>.*?</turn_context>", "", query, flags=re.DOTALL)
    return AutomaticSlideContext(
        query=query,
        sources=sources[:MAX_AUTOMATIC_SOURCES],
        omitted_sources=max(0, len(sources) - MAX_AUTOMATIC_SOURCES) + (initial.omitted_sources if initial else 0),
    )
