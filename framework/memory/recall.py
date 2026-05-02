"""Keyword search over archival memory lines.

Scoring is BM25-lite: per line, count the overlap between distinct stemmed
query tokens and stemmed line tokens, normalized by ``1 + log(line_len)`` so
verbose lines do not dominate purely by surface area. A phrase bonus of
``+1.0`` is added when the full lowercased query appears as a substring of
the line. Lines with neither token overlap nor a phrase match are dropped —
short-token-only lines (e.g. ``"i am ok"``) still match a phrase query that
contains them.
"""

import math
import re
from typing import NamedTuple

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_MIN_TOKEN_LEN = 3
_PHRASE_BONUS = 1.0


class ArchivalMemoryMatch(NamedTuple):
    """One matched archival-memory line with its relevance score."""

    content: str
    score: float
    line_number: int


def _stem(token: str) -> str:
    """Strip a small set of common English suffixes.

    Order matters: longer, more specific suffixes are tried first so that
    ``"running"`` collapses through ``"runn"``-via-``ing`` rather than the
    bare ``s`` rule firing first. The minimum stem length of 3 prevents
    over-stemming short words (``"is"`` -> ``""``).
    """
    for suffix in ("ing", "edly", "ies", "ied", "es", "ed", "ly", "s"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            return token[: -len(suffix)]
    return token


def _tokenize(text: str) -> list[str]:
    """Lowercase, strip punctuation, drop short tokens, then stem."""
    lowered = text.lower()
    raw = _TOKEN_SPLIT_RE.split(lowered)
    return [_stem(t) for t in raw if len(t) >= _MIN_TOKEN_LEN]


def search_archival_memory_scored(content: str, query: str, max_results: int | None = 10) -> list[ArchivalMemoryMatch]:
    """Return archival memory lines matching the query, ranked by relevance.

    If query is empty, returns all lines (supports "view all" mode).
    """
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if not lines:
        return []

    if not query.strip():
        # "View all" mode — the docstring promises every line, and
        # `recall_archival` (LLM memory tool) relies on this contract to
        # enumerate the full archive when the agent passes an empty query.
        # Don't apply `max_results` here; that cap is intended only as a
        # relevance-rank truncator for non-empty queries below.
        return [ArchivalMemoryMatch(content=line, score=1.0, line_number=idx + 1) for idx, line in enumerate(lines)]

    query_lower = query.lower()
    query_tokens = set(_tokenize(query_lower))

    scored: list[tuple[float, int, str]] = []
    for idx, line in enumerate(lines):
        line_lower = line.lower()
        line_tokens = _tokenize(line_lower)
        overlap = len(query_tokens & set(line_tokens)) if line_tokens else 0
        has_phrase = query_lower in line_lower
        if overlap == 0 and not has_phrase:
            continue

        score = (overlap / (1.0 + math.log(len(line_tokens)))) if line_tokens else 0.0
        if has_phrase:
            score += _PHRASE_BONUS

        if score > 0:
            scored.append((score, idx, line))

    scored.sort(key=lambda x: (-x[0], x[1]))
    selected = scored if max_results is None else scored[:max_results]
    return [ArchivalMemoryMatch(content=line, score=score, line_number=idx + 1) for score, idx, line in selected]


def search_archival_memory(content: str, query: str, max_results: int | None = 10) -> list[str]:
    """Return matching archival memory lines without scores."""
    return [match.content for match in search_archival_memory_scored(content, query, max_results)]
