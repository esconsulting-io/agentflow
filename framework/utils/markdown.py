"""Markdown-aware numbered citations shared by web search and research reports."""

import re

from framework.artifacts.markers import scan_markdown_code_state

_CITATION_MARKER_RE = re.compile(r"\[(\d+)\]")


def numbered_citation_markers(text: str) -> list[re.Match[str]]:
    """Find prose [n] markers, excluding code, escapes, and Markdown link labels."""
    markers: list[re.Match[str]] = []
    fence_char: str | None = None
    line_indent: int | None = 0
    fence_length = inline_length = cursor = 0
    for marker in _CITATION_MARKER_RE.finditer(text):
        fence_char, fence_length, inline_length, line_indent = scan_markdown_code_state(
            text[cursor : marker.start()], fence_char, fence_length, inline_length, line_indent
        )
        cursor = marker.end()
        backslashes = 0
        while marker.start() > backslashes and text[marker.start() - backslashes - 1] == "\\":
            backslashes += 1
        if fence_char is not None or inline_length or backslashes % 2:
            continue
        if text[marker.end() : marker.end() + 1] == "(":
            continue  # A Markdown link label carries its own destination.
        markers.append(marker)
    return markers
