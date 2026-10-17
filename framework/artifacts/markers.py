"""Server-owned artifact presentation marker syntax."""

from __future__ import annotations

from collections.abc import Iterator
import re

ARTIFACT_ID_PATTERN = re.compile(r"^art_[A-Za-z0-9_-]{1,128}$")
ARTIFACT_MARKER_TAG_NAME = "artifact-marker"
ARTIFACT_MARKER_TAG_PATTERN = re.compile(
    r'<artifact-marker type="(?P<artifact_type>[a-z0-9_]+)" '
    r'id="(?P<artifact_id>art_[A-Za-z0-9_-]{1,128})" '
    r'stream_status="(?P<stream_status>in_progress|executing|complete|error|cancelled)" '
    r'has_renderable_payload="(?P<renderable>true|false)"'
    r'(?: failure_reason="(?P<failure_reason>[a-z0-9_]+)")? />'
)
ARTIFACT_MARKER_TAG_CANDIDATE_PATTERN = re.compile(
    r"</?artifact-marker(?![A-Za-z0-9_-])(?:\"[^\"]*\"|'[^']*'|[^\"'>])*>"
)


def scan_markdown_code_state(
    text: str,
    fence_char: str | None = None,
    fence_length: int = 0,
    inline_length: int = 0,
) -> tuple[str | None, int, int]:
    """Return active backtick/tilde fence and inline-code state after ``text``."""
    index = 0
    while index < len(text):
        delimiter = text[index]
        if delimiter not in {"`", "~"}:
            index += 1
            continue
        run_length = 1
        while index + run_length < len(text) and text[index + run_length] == delimiter:
            run_length += 1
        preceding_backslashes = 0
        while index > preceding_backslashes and text[index - preceding_backslashes - 1] == "\\":
            preceding_backslashes += 1
        if fence_char is None and inline_length == 0 and preceding_backslashes % 2:
            index += run_length
            continue
        if run_length >= 3 and inline_length == 0:
            if fence_char is None:
                fence_char = delimiter
                fence_length = run_length
            elif delimiter == fence_char and run_length >= fence_length:
                fence_char = None
                fence_length = 0
        elif delimiter == "`" and fence_char is None:
            if inline_length == 0:
                inline_length = run_length
            elif run_length == inline_length:
                inline_length = 0
        index += run_length
    return fence_char, fence_length, inline_length


def _presentation_markers(content: str) -> Iterator[re.Match[str]]:
    fence_char: str | None = None
    fence_length = 0
    inline_length = 0
    cursor = 0
    for marker in ARTIFACT_MARKER_TAG_PATTERN.finditer(content):
        fence_char, fence_length, inline_length = scan_markdown_code_state(
            content[cursor : marker.start()],
            fence_char,
            fence_length,
            inline_length,
        )
        if fence_char is None and inline_length == 0:
            yield marker
        cursor = marker.end()


def split_artifact_markers(content: str) -> tuple[str, list[str]]:
    """Separate visible prose from valid server marker IDs outside Markdown code."""
    ids: dict[str, None] = {}
    parts: list[str] = []
    cursor = 0
    for marker in _presentation_markers(content):
        parts.append(content[cursor : marker.start()])
        ids[marker.group("artifact_id")] = None
        cursor = marker.end()
    parts.append(content[cursor:])
    return "".join(parts), list(ids)


def artifact_marker_ids(content: str) -> list[str]:
    """Return unique IDs from valid server markers outside Markdown code."""
    return split_artifact_markers(content)[1]


def project_artifact_history(content: str) -> tuple[str, list[dict[str, str]]]:
    """Separate historical presentation facts from assistant prose and code examples."""
    parts: list[str] = []
    facts: list[dict[str, str]] = []
    cursor = 0
    for marker in _presentation_markers(content):
        parts.append(content[cursor : marker.start()])
        parts.append(f'<artifact ref="{marker.group("artifact_id")}" />')
        facts.append({key: value for key, value in marker.groupdict().items() if value is not None})
        cursor = marker.end()
    parts.append(content[cursor:])
    return "".join(parts), facts
