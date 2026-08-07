"""Word-level diff markup for tracked-changes PDF rendering."""

from __future__ import annotations

from difflib import SequenceMatcher
import re

_WORD_SPLIT = re.compile(r"(\s+)")


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _tokens(text: str) -> list[str]:
    return [part for part in _WORD_SPLIT.split(text) if part]


def word_diff_markup(before: str, after: str, *, rewrite_threshold: float = 0.45) -> str:
    """Return reportlab Paragraph markup with strikethrough deletions and underlined insertions."""
    before = before.strip()
    after = after.strip()
    if before == after:
        return _escape(before)

    ratio = SequenceMatcher(None, before, after).ratio()
    if ratio < rewrite_threshold:
        parts = []
        if before:
            parts.append(f'<strike><font color="#666666">{_escape(before)}</font></strike>')
        if after:
            if parts:
                parts.append("<br/><br/>")
            parts.append(f"<u>{_escape(after)}</u>")
        return "".join(parts)

    before_tokens = _tokens(before)
    after_tokens = _tokens(after)
    matcher = SequenceMatcher(None, before_tokens, after_tokens)
    chunks: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        before_chunk = "".join(before_tokens[i1:i2])
        after_chunk = "".join(after_tokens[j1:j2])
        if tag == "equal":
            chunks.append(_escape(before_chunk))
        elif tag == "delete":
            chunks.append(f'<strike><font color="#666666">{_escape(before_chunk)}</font></strike>')
        elif tag == "insert":
            chunks.append(f"<u>{_escape(after_chunk)}</u>")
        elif tag == "replace":
            if before_chunk:
                chunks.append(f'<strike><font color="#666666">{_escape(before_chunk)}</font></strike>')
            if after_chunk:
                chunks.append(f"<u>{_escape(after_chunk)}</u>")
    return "".join(chunks)
