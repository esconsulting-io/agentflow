"""Server-owned artifact presentation markers and embedded JSON syntax."""

from __future__ import annotations

from collections.abc import Iterator
import json
import re
from typing import Any

_FENCE_CLOSE_TRAILER = re.compile(r"[ \t\r]*\n")

ARTIFACT_ID_PATTERN = re.compile(r"^art_[A-Za-z0-9_-]{1,128}$")
ARTIFACT_MARKER_TAG_NAME = "artifact-marker"
ARTIFACT_MARKER_TAG_PATTERN = re.compile(
    r'<artifact-marker type="(?P<artifact_type>[a-z0-9_]+)" '
    r'id="(?P<artifact_id>art_[A-Za-z0-9_-]{1,128})" '
    r'stream_status="(?P<stream_status>in_progress|executing|complete|error|cancelled)" '
    r'has_renderable_payload="(?P<renderable>true|false)"'
    r'(?: failure_reason="(?P<failure_reason>[a-z0-9_]+)")?'
    r'(?: display_mode="(?P<display_mode>inline|panel)")? />'
)
ARTIFACT_MARKER_TAG_CANDIDATE_PATTERN = re.compile(
    r"</?artifact-marker(?![A-Za-z0-9_-])(?:\"[^\"]*\"|'[^']*'|[^\"'>])*>"
)


def scan_markdown_code_state(
    text: str,
    fence_char: str | None = None,
    fence_length: int = 0,
    inline_length: int = 0,
    line_indent: int | None = 0,
) -> tuple[str | None, int, int, int | None]:
    """Track code delimiters and indentation; confirm closing fences only at a newline."""
    index = 0
    while index < len(text):
        delimiter = text[index]
        if delimiter not in {"`", "~"}:
            if delimiter == "\n":
                line_indent = 0
            elif line_indent is not None:
                line_indent = line_indent + 1 if delimiter == " " and line_indent < 3 else None
            index += 1
            continue
        run_length = 1
        while index + run_length < len(text) and text[index + run_length] == delimiter:
            run_length += 1
        at_fence_start = line_indent is not None
        line_indent = None
        preceding_backslashes = 0
        while index > preceding_backslashes and text[index - preceding_backslashes - 1] == "\\":
            preceding_backslashes += 1
        if fence_char is None and inline_length == 0 and preceding_backslashes % 2:
            index += run_length
            continue
        if run_length >= 3 and inline_length == 0 and at_fence_start:
            if fence_char is None:
                fence_char = delimiter
                fence_length = run_length
            elif (
                delimiter == fence_char
                and run_length >= fence_length
                and _FENCE_CLOSE_TRAILER.match(text, index + run_length)
            ):
                fence_char = None
                fence_length = 0
        elif delimiter == "`" and fence_char is None:
            if inline_length == 0:
                inline_length = run_length
            elif run_length == inline_length:
                inline_length = 0
        index += run_length
    return fence_char, fence_length, inline_length, line_indent


def iter_artifact_markers(content: str) -> Iterator[re.Match[str]]:
    """Yield valid presentation markers outside Markdown code, retaining their positions."""
    fence_char: str | None = None
    fence_length = 0
    inline_length = 0
    line_indent: int | None = 0
    cursor = 0
    for marker in ARTIFACT_MARKER_TAG_PATTERN.finditer(content):
        fence_char, fence_length, inline_length, line_indent = scan_markdown_code_state(
            content[cursor : marker.start()],
            fence_char,
            fence_length,
            inline_length,
            line_indent,
        )
        if fence_char is None and inline_length == 0:
            yield marker
        cursor = marker.end()
        line_indent = None


def split_artifact_markers(content: str) -> tuple[str, list[str]]:
    """Separate visible prose from valid server marker IDs outside Markdown code."""
    ids: dict[str, None] = {}
    parts: list[str] = []
    cursor = 0
    for marker in iter_artifact_markers(content):
        parts.append(content[cursor : marker.start()])
        ids[marker.group("artifact_id")] = None
        cursor = marker.end()
    parts.append(content[cursor:])
    return "".join(parts), list(ids)


def artifact_marker_ids(content: str) -> list[str]:
    """Return unique IDs from valid server markers outside Markdown code."""
    return split_artifact_markers(content)[1]


def project_artifact_history(content: str) -> tuple[str, list[dict[str, str]]]:
    """Separate historical presentation facts from assistant prose and code examples.

    Only complete, renderable markers become artifact refs in prose; failed or partial markers survive as facts alone
    so the model never re-presents a broken artifact.
    """
    parts: list[str] = []
    facts: list[dict[str, str]] = []
    cursor = 0
    for marker in iter_artifact_markers(content):
        parts.append(content[cursor : marker.start()])
        if marker.group("stream_status") == "complete" and marker.group("renderable") == "true":
            parts.append(f'<artifact ref="{marker.group("artifact_id")}" />')
        facts.append({key: value for key, value in marker.groupdict().items() if value is not None})
        cursor = marker.end()
    parts.append(content[cursor:])
    return "".join(parts), facts


HTML_ATTRIBUTE_PATTERN = re.compile(r"([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(['\"])(.*?)\2", re.DOTALL)

RESULT_CACHE_ID_PATTERN = re.compile(r"^cr_[a-f0-9]{12}$")


def json_for_xml(value: Any, *, attr: bool = False) -> str:
    """Serialize JSON so cache-ref payload cannot close or inject the surrounding XML.

    ``<``/``>``/``&`` are rewritten to ``\\uXXXX`` JSON escapes — still valid
    JSON that decodes back to the original value, but the XML/HTML parser never
    sees a literal tag delimiter. A backtick becomes ``\\u0060`` too, so cached
    data cannot open a markdown code span that hides later tags in the stream.
    ``ensure_ascii`` stays at the json default so non-ASCII is already
    ``\\uXXXX``-escaped. When the JSON sits in a single-quoted attribute, ``'``
    is escaped to ``&#39;`` as well.
    """
    serialized = (
        json.dumps(value, default=str)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("`", "\\u0060")
    )
    if attr:
        serialized = serialized.replace("'", "&#39;")
    return serialized
