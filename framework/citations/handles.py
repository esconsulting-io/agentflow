"""Citation handles: the short ``cN`` names the model cites sources by.

When a knowledge-base/web-search result or authorized document page is rendered for the model, the
server gives each citable source a handle (``c1``, ``c2``, ...) from one
per-conversation counter shared by these source types and by every delegated
sub-agent of the conversation. The model cites with ``<cite ref="c3"/>``;
before any text leaves the system the reference is expanded to the full cite
tag the SPA renders, built from the source's canonical citation.

A source keeps its handle for the life of the conversation, so ``c3`` always
names the same source:

- a knowledge-base chunk is identified by its exact ``citation_id``;
- a web source is identified by its exact ``url``.
- an attachment or KB document page binds its exact locator, extracted-text SHA256 and line range.

Reference grammar. A cite reference is an opening ``<cite>`` tag whose only
attribute is ``ref``, double-quoted, naming a handle:

- ``<cite ref="c3"/>`` (the form the model is taught), ``<cite ref="c3" />``;
- ``<cite ref="c3">label</cite>``: the opener is expanded in place and the
  model's inner text and closing tag pass through, where the SPA shows the
  inner text as the citation's label.

Any other opening ``<cite>`` tag that carries a ``ref`` attribute is a
malformed reference. Cite tags without ``ref`` (the ``file`` and
``conversation`` types the model still writes in full) are not references and
pass through untouched.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from html import escape
import json
import re
from typing import Any, ClassVar, Literal
from uuid import UUID

CitationType = Literal["kb", "web", "file", "kb_document", "wiki"]


class CitationHandleContractError(ValueError):
    """A reserved source handle violates the model-facing citation contract."""


MAX_CITATION_ORDINAL = 999_999_999
# A 500-character Wiki path may require 12 URI characters per Unicode scalar.
MAX_CITE_OPENER_CHARS = 8192
_CITATION_HANDLE_REGEX = r"c[1-9][0-9]{0,8}"
_CITATION_HANDLE_PATTERN = re.compile(_CITATION_HANDLE_REGEX)

# An opening cite tag (self-closing or not). Attribute values are quoted, so a
# ``>`` inside one never ends the tag.
CITE_OPENER_PATTERN = re.compile(r"<cite(?=[\s/>])(?:\"[^\"]*\"|'[^']*'|[^\"'>])*>")
_CITE_REF_OPENER_PATTERN = re.compile(rf'<cite ref="(?P<handle>{_CITATION_HANDLE_REGEX})"(?P<close> ?/)?>')
_ATTRIBUTE_NAME_PATTERN = re.compile(r"""\s([^\s=/>"']+)\s*(?:=\s*(?:"[^"]*"|'[^']*'|[^\s"'>]+))?""")
_CITE_TAG_NAME = "<cite"


@dataclass(frozen=True, slots=True)
class KbCitation:
    """A knowledge-base chunk, cited by its exact ``citation_id``."""

    citation_id: str
    file: str | None
    chunk_index: int

    citation_type: ClassVar[CitationType] = "kb"

    @property
    def source_identity(self) -> str:
        return self.citation_id

    def attributes(self) -> tuple[tuple[str, str], ...]:
        file_attribute = (("file", self.file),) if self.file is not None else ()
        return (("id", self.citation_id), *file_attribute, ("chunk_index", str(self.chunk_index)))

    def to_json(self) -> dict[str, Any]:
        return {
            "type": "kb",
            "id": self.citation_id,
            "chunk_index": self.chunk_index,
            **({"file": self.file} if self.file is not None else {}),
        }


@dataclass(frozen=True, slots=True)
class WebCitation:
    """A web page, cited by its exact ``url``."""

    url: str
    title: str | None
    description: str | None

    citation_type: ClassVar[CitationType] = "web"

    @property
    def source_identity(self) -> str:
        return self.url

    def attributes(self) -> tuple[tuple[str, str], ...]:
        optional = (("title", self.title), ("description", self.description))
        return (("url", self.url), *((name, value) for name, value in optional if value is not None))

    def to_json(self) -> dict[str, Any]:
        return {"type": "web", **dict(self.attributes())}


@dataclass(frozen=True, slots=True)
class PageCitation:
    """One successfully read source page, identified by exact text digest and line range."""

    citation_type: Literal["file", "kb_document"]
    locator: str
    file: str
    start_line: int
    end_line: int
    text_sha256: str
    kb_name: str | None = None

    def __post_init__(self) -> None:
        if self.citation_type not in {"file", "kb_document"}:
            raise ValueError("Unsupported page citation type")
        _validate_citation_text(self.locator, "locator")
        _validate_citation_text(self.file, "file")
        if (
            type(self.start_line) is not int
            or type(self.end_line) is not int
            or not 1 <= self.start_line <= self.end_line
        ):
            raise ValueError("Page citation requires an exact positive line range")
        if not isinstance(self.text_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", self.text_sha256) is None:
            raise ValueError("Page citation requires an exact text SHA256")
        if self.citation_type == "kb_document":
            _validate_citation_text(self.kb_name, "kb_name")
            from framework.knowledge.citation_locator import parse_kb_document_locator

            parse_kb_document_locator(self.locator)
        elif self.kb_name is not None:
            raise ValueError("File citation cannot declare a KB name")
        elif str(UUID(self.locator)) != self.locator:
            raise ValueError("File citation requires a canonical attachment UUID")

    @property
    def source_identity(self) -> str:
        return json.dumps([self.locator, self.text_sha256, self.start_line, self.end_line], separators=(",", ":"))

    def attributes(self) -> tuple[tuple[str, str], ...]:
        if self.citation_type == "file":
            return (
                ("id", self.locator),
                ("file", self.file),
                ("start_line", str(self.start_line)),
                ("end_line", str(self.end_line)),
                ("text_sha256", self.text_sha256),
            )
        assert self.kb_name is not None
        return (
            ("url", self.locator),
            ("file", self.file),
            ("kb_name", self.kb_name),
            ("start_line", str(self.start_line)),
            ("end_line", str(self.end_line)),
            ("text_sha256", self.text_sha256),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "type": self.citation_type,
            "locator": self.locator,
            "file": self.file,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "text_sha256": self.text_sha256,
            "kb_name": self.kb_name,
        }


@dataclass(frozen=True, slots=True)
class WikiCitation:
    """An exact authorized personal wiki revision, never a pointer to the latest page."""

    locator: str
    citation_type: ClassVar[CitationType] = "wiki"

    def __post_init__(self) -> None:
        from framework.wiki.citation import parse_wiki_citation_locator

        parse_wiki_citation_locator(self.locator)

    @property
    def source_identity(self) -> str:
        return self.locator

    def attributes(self) -> tuple[tuple[str, str], ...]:
        from framework.wiki.citation import parse_wiki_citation_locator

        path, _, _ = parse_wiki_citation_locator(self.locator)
        return (("url", self.locator), ("file", path))

    def to_json(self) -> dict[str, Any]:
        return {"type": "wiki", "locator": self.locator}


Citation = KbCitation | WebCitation | PageCitation | WikiCitation


def _validate_citation_text(value: Any, key: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"citation {key!r} must be a non-empty string")
    return value


def _optional_citation_text(payload: Mapping[str, Any], key: str) -> str | None:
    if key not in payload:
        return None
    return _validate_citation_text(payload[key], key)


def build_kb_citation(*, citation_id: Any, file: Any, chunk_index: Any) -> KbCitation:
    """Validate and build a knowledge-base citation."""
    if isinstance(chunk_index, bool) or not isinstance(chunk_index, int) or chunk_index < 0:
        raise ValueError("kb citation chunk_index must be a non-negative integer")
    return KbCitation(
        citation_id=_validate_citation_text(citation_id, "id"),
        file=_validate_citation_text(file, "file") if file is not None else None,
        chunk_index=chunk_index,
    )


def build_web_citation(citation: Mapping[str, Any]) -> WebCitation:
    """Validate and build a web citation from search_web's ``citation`` object."""
    unknown = set(citation) - {"type", "url", "title", "description"}
    if unknown or citation.get("type") != "web":
        raise ValueError(f"web citation must be a type='web' object with url/title/description, got {sorted(citation)}")
    return WebCitation(
        url=_validate_citation_text(citation.get("url"), "url"),
        title=_optional_citation_text(citation, "title"),
        description=_optional_citation_text(citation, "description"),
    )


def citation_from_json(payload: Mapping[str, Any]) -> Citation:
    """Rebuild a stored canonical citation, rejecting any shape other than the one ``to_json`` writes."""
    citation_type = payload.get("type")
    if citation_type == "kb":
        if not {"type", "id", "chunk_index"} <= set(payload) <= {"type", "id", "file", "chunk_index"}:
            raise ValueError(f"stored kb citation has unexpected fields {sorted(payload)}")
        return build_kb_citation(
            citation_id=payload["id"],
            file=_optional_citation_text(payload, "file"),
            chunk_index=payload["chunk_index"],
        )
    if citation_type == "wiki":
        if set(payload) != {"type", "locator"}:
            raise ValueError("Stored wiki citation has unexpected fields")
        return WikiCitation(locator=payload["locator"])
    if citation_type == "web":
        return build_web_citation(payload)
    if citation_type in {"file", "kb_document"}:
        if set(payload) != {"type", "locator", "file", "start_line", "end_line", "text_sha256", "kb_name"}:
            raise ValueError("Stored page citation has unexpected fields")
        return PageCitation(
            citation_type=citation_type,
            locator=payload["locator"],
            file=payload["file"],
            start_line=payload["start_line"],
            end_line=payload["end_line"],
            text_sha256=payload["text_sha256"],
            kb_name=payload["kb_name"],
        )
    raise ValueError(f"stored citation has unsupported type {citation_type!r}")


def citation_handle(ordinal: int) -> str:
    if isinstance(ordinal, bool) or not isinstance(ordinal, int) or not 1 <= ordinal <= MAX_CITATION_ORDINAL:
        raise ValueError("citation handle ordinal must be an integer between 1 and 999999999")
    return f"c{ordinal}"


def citation_handle_ordinal(handle: str) -> int:
    if not isinstance(handle, str) or _CITATION_HANDLE_PATTERN.fullmatch(handle) is None:
        raise ValueError(f"malformed citation handle {handle!r}")
    return int(handle[1:])


def render_cite_opener(citation: Citation) -> str:
    """The opening tag of the full cite the SPA renders: ``type`` first, then the type's attributes in order."""
    attributes = (("type", citation.citation_type), *citation.attributes())
    # Citation descriptions can contain Markdown tables. XML character
    # references preserve their row boundaries through attribute parsing.
    encoded_attributes = []
    for name, value in attributes:
        encoded = escape(value, quote=True).replace("\r", "&#13;").replace("\n", "&#10;")
        encoded_attributes.append(f'{name}="{encoded}"')
    return "<cite " + " ".join(encoded_attributes) + ">"


def render_cite_tag(citation: Citation) -> str:
    """The full cite tag a ``<cite ref="cN"/>`` reference expands to."""
    return f"{render_cite_opener(citation)}</cite>"


@dataclass(frozen=True, slots=True)
class CiteReference:
    """One opening cite tag in model text that carries a ``ref`` attribute."""

    start: int
    end: int
    handle: str | None
    self_closing: bool


def find_cite_references(text: str) -> list[CiteReference]:
    """Every cite reference in ``text``; ``handle`` is ``None`` for a malformed one."""
    references: list[CiteReference] = []
    for match in CITE_OPENER_PATTERN.finditer(text):
        opener = match.group(0)
        exact = _CITE_REF_OPENER_PATTERN.fullmatch(opener)
        if exact is not None:
            references.append(
                CiteReference(match.start(), match.end(), exact.group("handle"), exact.group("close") is not None)
            )
        elif "ref" in _ATTRIBUTE_NAME_PATTERN.findall(opener):
            references.append(CiteReference(match.start(), match.end(), None, opener.endswith("/>")))
    return references


def referenced_ordinals(text: str) -> frozenset[int]:
    """Ordinals of the well-formed cite references in ``text``."""
    return frozenset(
        citation_handle_ordinal(reference.handle)
        for reference in find_cite_references(text)
        if reference.handle is not None
    )


def partial_cite_opener_start(text: str) -> int | None:
    """Where a trailing, still-incomplete ``<cite`` opener starts, if ``text`` ends in one.

    A stream holds that tail back until the opener's ``>`` arrives, so a
    reference is never expanded (or passed on) half-written. The tail is any
    prefix of ``<cite`` or a ``<cite`` opener whose closing ``>`` has not yet
    arrived, bounded so a stray ``<cite`` in prose cannot hold output forever.
    """
    start = text.rfind("<")
    if start == -1:
        return None
    tail = text[start:]
    if len(tail) <= len(_CITE_TAG_NAME):
        return start if _CITE_TAG_NAME.startswith(tail) else None
    if not tail.startswith(_CITE_TAG_NAME) or tail[len(_CITE_TAG_NAME)] not in " \t\r\n/":
        return None
    if len(tail) > MAX_CITE_OPENER_CHARS:
        return None
    return start if CITE_OPENER_PATTERN.match(tail) is None else None
