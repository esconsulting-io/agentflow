"""Keyword search over archival memory lines."""

import re


def search_archival_memory(content: str, query: str, max_results: int = 10) -> list[str]:
    """Return archival memory lines matching the query, ranked by relevance.

    If query is empty, returns all lines (supports "view all" mode).
    """
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if not lines:
        return []

    if not query.strip():
        return lines

    query_lower = query.lower()
    tokens = [t for t in re.split(r"[^a-z0-9]+", query_lower) if len(t) >= 3]

    scored: list[tuple[int, str]] = []
    for line in lines:
        haystack = line.lower()
        score = 0
        if query_lower in haystack:
            score += 100
        for token in tokens:
            if token in haystack:
                score += 3
        if score > 0:
            scored.append((score, line))

    scored.sort(key=lambda x: -x[0])
    return [line for _, line in scored[:max_results]]
