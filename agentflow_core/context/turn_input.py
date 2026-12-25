"""Persist and replay the model-visible part of a user turn."""

from __future__ import annotations

import html
from pathlib import PurePosixPath
import re
from typing import Any

from agentflow_core.image_formats import VISION_FILE_TYPES

TURN_INPUT_ENRICHMENT_KEY = "turn_input"


TURN_INPUT_KIND_TEXT = "text"


TURN_INPUT_KIND_PARTS = "parts"


def build_turn_input_artifact(content: str | list[dict[str, Any]]) -> dict[str, Any]:
    """Build the persisted replay artifact for a model-visible user turn."""
    if isinstance(content, str):
        return {"kind": TURN_INPUT_KIND_TEXT, "content": replay_turn_content(content)}
    if isinstance(content, list) and all(isinstance(part, dict) for part in content):
        return {"kind": TURN_INPUT_KIND_PARTS, "content": replay_turn_content(content)}
    raise ValueError("turn input content must be a string or a list of content-part objects")


def extract_turn_input_content(
    turn_input: dict[str, Any] | None,
) -> str | list[dict[str, Any]] | None:
    """Extract persisted model-visible user-turn content from a conversation part."""
    if turn_input is None:
        return None
    if not isinstance(turn_input, dict):
        raise ValueError("turn input payload must be an object")

    kind = turn_input.get("kind")
    content = turn_input.get("content")
    if kind == TURN_INPUT_KIND_TEXT:
        if not isinstance(content, str):
            raise ValueError("text turn input must contain string content")
        return replay_turn_content(content)
    if kind == TURN_INPUT_KIND_PARTS:
        if not isinstance(content, list) or any(not isinstance(part, dict) for part in content):
            raise ValueError("parts turn input must contain a list of content-part objects")
        return replay_turn_content(content)
    raise ValueError(f"unsupported turn input kind: {kind!r}")


DEFERRED_ATTACHMENT_BODY = (
    "Content was omitted from this turn because the remaining model context was insufficient. "
    "The original attachment is still available; read it with read_attachment(file_id=<this attachment UUID>), "
    "continuing from each page's Next start_line."
)


DEFERRED_IMAGE_ATTACHMENT_BODY = (
    "Image description omitted from history. If the image is not shown with this message, view it with "
    "view_file(source=<this attachment UUID>)."
)


_ATTACHED_DOCUMENT_TAG_RE = re.compile(
    r'(?P<open><attached_document\b(?=[^>]*\bid="[^"]+")(?=[^>]*\bfile="[^"]+")'
    r'(?=[^>]*\btype="file")(?P<attrs>[^>]*)>)(?P<body>.*?)(?P<close></attached_document>)',
    re.DOTALL,
)


_TURN_CONTEXT_RE = re.compile(r"<turn_context\b[^>]*>.*?</turn_context>", re.DOTALL)


_ATTACHMENT_STATUS_RE = re.compile(r'\sstatus="[^"]*"')


_ATTACHMENT_FILE_RE = re.compile(r'\bfile="(?P<file>[^"]*)"')


def _deferred_body(attrs: str) -> str:
    """The body a deferred attachment replays with: images point to ``view_file``, documents to ``read_attachment``."""
    file_match = _ATTACHMENT_FILE_RE.search(attrs)
    is_image = file_match is not None and PurePosixPath(html.unescape(file_match.group("file"))).suffix.lower() in (
        VISION_FILE_TYPES
    )
    return DEFERRED_IMAGE_ATTACHMENT_BODY if is_image else DEFERRED_ATTACHMENT_BODY


def _defer_document_tag(match: re.Match[str]) -> str:
    """Replace one document body while retaining its UUID/title manifest."""
    attrs = match.group("attrs")
    attrs = _ATTACHMENT_STATUS_RE.sub(' status="deferred"', attrs, count=1)
    if 'status="deferred"' not in attrs:
        attrs = f'{attrs} status="deferred"'
    return f"<attached_document{attrs}>{_deferred_body(attrs)}</attached_document>"


def _point_deferred_images_to_view_file(text: str) -> str:
    """Re-render image attachments a stored turn deferred with the ``read_attachment`` body."""

    def _replace(match: re.Match[str]) -> str:
        if 'status="deferred"' not in match.group("attrs") or match.group("body") != DEFERRED_ATTACHMENT_BODY:
            return match.group(0)
        return f"{match.group('open')}{_deferred_body(match.group('attrs'))}{match.group('close')}"

    return _ATTACHED_DOCUMENT_TAG_RE.sub(_replace, text)


def _defer_next_attached_document_tag(content: str, *, shrinking_only: bool) -> tuple[str, bool]:
    matches = list(_ATTACHED_DOCUMENT_TAG_RE.finditer(content))
    for match in reversed(matches):
        attrs = match.group("attrs")
        status_match = re.search(r'status="([^"]*)"', attrs)
        if status_match and status_match.group(1) not in {"ready", "inline", "partial"}:
            continue
        replacement = _defer_document_tag(match)
        if shrinking_only and len(replacement) >= len(match.group(0)):
            continue
        return content[: match.start()] + replacement + content[match.end() :], True
    return content, False


def defer_next_attached_document(content: Any, *, shrinking_only: bool = False) -> tuple[Any, bool]:
    """Defer the last inline attachment body in a message, if one is present.

    The returned value keeps every attachment tag's ``id`` and ``file``
    attributes, so a context-budget fallback still gives the agent a complete
    UUID/title manifest for explicit ``read_attachment`` retrieval. Only ready inline
    document bodies are deferred; processing, unavailable, and already-deferred
    markers are left intact.
    """

    if isinstance(content, str):
        contexts = list(_TURN_CONTEXT_RE.finditer(content))
        for context in reversed(contexts):
            updated_context, changed = _defer_next_attached_document_tag(
                context.group(0), shrinking_only=shrinking_only
            )
            if changed:
                return content[: context.start()] + updated_context + content[context.end() :], True
        return content, False

    if isinstance(content, list):
        copied = list(content)
        for index in range(len(copied) - 1, -1, -1):
            part = copied[index]
            if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                continue
            updated, changed = defer_next_attached_document(part["text"], shrinking_only=shrinking_only)
            if changed:
                copied[index] = {**part, "text": updated}
                return copied, True
        return content, False

    return content, False


def replay_turn_content(content: str | list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    """A user turn as history replays it: attachment manifests and image references, no file payloads or pixels."""
    if isinstance(content, str):
        stripped = content
        while True:
            stripped, changed = defer_next_attached_document(stripped)
            if not changed:
                return _point_deferred_images_to_view_file(stripped)

    stripped_parts = [part for part in content if part.get("type") != "image_url"]
    while True:
        updated, changed = defer_next_attached_document(stripped_parts)
        if not changed:
            return [
                {**part, "text": _point_deferred_images_to_view_file(part["text"])}
                if part.get("type") == "text" and isinstance(part.get("text"), str)
                else part
                for part in updated
            ]
        stripped_parts = updated
