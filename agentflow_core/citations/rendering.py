"""Parse expanded citations for destination renderers without changing saved responses."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from html import escape, unescape
import re
from urllib.parse import urlsplit

from defusedxml.ElementTree import ParseError, fromstring

from agentflow_core.citations.handles import CITE_OPENER_PATTERN, MAX_CITE_OPENER_CHARS

MAX_CITE_BODY_CHARS = 8192
_SPECIAL = re.compile(r"[<`~\\]")
_CITE_CLOSE = "</cite>"


@dataclass(frozen=True, slots=True)
class CitationDisplay:
    """Destination-independent label and optional safe HTTP(S) source link."""

    label: str
    url: str | None


class CitationTextRenderer:
    """Render citations with a destination callback, optionally preserving Markdown code.

    Waiting for incomplete openers and bodies is bounded independently. Overlong or unfinished
    markup is emitted literally (HTML-escaped) so malformed output cannot withhold
    the rest of the answer. Body chunks are accumulated once; only a possible
    closing-tag prefix is rescanned between feeds.
    """

    def __init__(
        self, format_citation: Callable[[CitationDisplay], str], *, preserve_code_literals: bool = True
    ) -> None:
        self._format_citation = format_citation
        self._preserve_code_literals = preserve_code_literals
        self._opener: str | None = None
        self._body_parts: list[str] = []
        self._body_chars = 0
        self._pending = ""
        self._code_delimiter = ""

    def feed(self, text: str, *, final: bool = False) -> str:
        """Return the next complete display fragment; final input releases literal tails."""
        source = self._pending + text
        pieces: list[str] = []
        position = 0
        while position < len(source):
            if self._opener is not None:
                tail = source[position:]
                close = tail.find(_CITE_CLOSE)
                body_end = close if close >= 0 else (len(tail) if final else max(0, len(tail) - len(_CITE_CLOSE) + 1))
                remaining = MAX_CITE_BODY_CHARS - self._body_chars
                if body_end > remaining:
                    self._body_parts.append(tail[:remaining])
                    pieces.append(escape(self._opener + "".join(self._body_parts), quote=False))
                    self._opener = None
                    self._body_parts = []
                    position += remaining
                    continue
                if close >= 0 or final:
                    self._body_parts.append(tail[:body_end])
                    body = "".join(self._body_parts)
                    pieces.append(
                        self._render_citation(self._opener, body)
                        if close >= 0
                        else escape(self._opener + body, quote=False)
                    )
                    self._opener = None
                    self._body_parts = []
                    position += body_end + (len(_CITE_CLOSE) if close >= 0 else 0)
                    continue
                # Only the possible closing-tag prefix is rescanned on the next feed.
                keep = min(len(_CITE_CLOSE) - 1, len(tail))
                stable = tail[:-keep] if keep else tail
                if stable:
                    self._body_parts.append(stable)
                self._body_chars += len(stable)
                position = len(source) - keep
                break
            match = _SPECIAL.search(source, position)
            if match is None:
                pieces.append(source[position:])
                position = len(source)
                break
            start = match.start()
            pieces.append(source[position:start])
            tail = source[start:]
            marker = tail[0]
            end = start + 1
            if self._preserve_code_literals and marker == "\\" and not self._code_delimiter:
                if len(tail) == 1 and not final:
                    position = start
                    break
                end = min(start + 2, len(source))
            elif self._preserve_code_literals and marker in "`~":
                while end < len(source) and source[end] == marker:
                    end += 1
                if end == len(source) and not final:
                    position = start
                    break
                delimiter = source[start:end]
                if not self._code_delimiter and (marker == "`" or len(delimiter) >= 3):
                    self._code_delimiter = delimiter
                elif delimiter == self._code_delimiter or (
                    len(self._code_delimiter) >= 3
                    and marker == self._code_delimiter[0]
                    and len(delimiter) >= len(self._code_delimiter)
                ):
                    self._code_delimiter = ""
            elif marker == "<" and not self._code_delimiter:
                if tail.startswith(_CITE_CLOSE):
                    pieces.append(escape(_CITE_CLOSE, quote=False))
                    position = start + len(_CITE_CLOSE)
                    continue
                if _CITE_CLOSE.startswith(tail) and not final:
                    position = start
                    break
                if "<cite".startswith(tail) or (tail.startswith("<cite") and len(tail) > 5 and tail[5] in " \t\r\n/"):
                    opener = CITE_OPENER_PATTERN.match(source, start)
                    if opener is None:
                        if not final and len(tail) <= MAX_CITE_OPENER_CHARS:
                            position = start
                            break
                        end = start + min(len(tail), MAX_CITE_OPENER_CHARS)
                        pieces.append(escape(source[start:end], quote=False))
                        position = end
                        continue
                    end = opener.end()
                    if opener.group().endswith("/>"):
                        pieces.append(self._render_citation(opener.group(), ""))
                    else:
                        self._opener = opener.group()
                        self._body_chars = 0
                    position = end
                    continue
            pieces.append(source[start:end])
            position = end
        if final and self._opener is not None:
            pieces.append(escape(self._opener + "".join(self._body_parts), quote=False))
            self._opener = None
            self._body_parts = []
        self._pending = source[position:]
        return "".join(pieces)

    def _render_citation(self, opener: str, body: str) -> str:
        return self._format_citation(_citation_display(opener, body))


def _citation_display(opener: str, body: str) -> CitationDisplay:
    try:
        attributes = fromstring(opener if opener.endswith("/>") else opener[:-1] + "/>").attrib
    except ParseError:
        attributes = {}
    url = attributes.get("url", "")
    is_web_url = _is_web_url(url)
    label = " ".join(
        (
            unescape(body).strip()
            or attributes.get("title")
            or attributes.get("file")
            or attributes.get("name")
            or attributes.get("source_name")
            or (url if is_web_url else "")
            or "Source"
        ).split()
    )
    return CitationDisplay(label=label, url=url if is_web_url else None)


def _is_web_url(url: str) -> bool:
    if any(character.isspace() or ord(character) < 32 for character in url):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme in {"https", "http"} and bool(parts.hostname) and parts.username is None
    except ValueError:
        return False
