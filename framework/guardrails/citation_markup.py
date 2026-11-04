"""Optional final-response locator validation for the canonical citation types."""

from collections.abc import Iterator, Mapping
import re

from framework.artifacts.markers import scan_markdown_code_state

_XML_ENTITIES = re.compile(r"&(?:quot|apos|lt|gt|amp|#(?:[0-9]+|x[0-9a-fA-F]+));")
_NAMED_ENTITIES = {"quot": '"', "apos": "'", "lt": "<", "gt": ">", "amp": "&"}
# ECMAScript trim / regex whitespace, as used by the SPA citation parser.
_JS_WHITESPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_JS_LINE_TERMINATORS = "\n\r\u2028\u2029"
_WS = f"[{re.escape(_JS_WHITESPACE)}]"
_ATTRIBUTES = re.compile(rf"(\w+)=(['\"])((?:(?!\2)[^{_JS_LINE_TERMINATORS}])*)\2", re.ASCII)
# The SPA's tag-name boundary: whitespace, ``>`` or ``/>`` after ``<cite``.
_CITE_OPENING = re.compile(rf"<cite(?={_WS}|>|/>)")
_OPENING_TAG = re.compile(
    rf"((?:{_WS}+\w+=(?:\"[^\"{_JS_LINE_TERMINATORS}]*\"|'[^'{_JS_LINE_TERMINATORS}]*'))*){_WS}*(/?)>",
    re.ASCII,
)
# Each required field lists the attribute names the SPA accepts for it, canonical name first.
_REQUIRED: dict[str, tuple[tuple[str, ...], ...]] = {
    "web": (("url", "source_url"),),
    "file": (("id",), ("file", "source_file")),
    "conversation": (("id",), ("title",)),
}
_MAX_FEEDBACK = 8


def _decode_entity(match: re.Match[str]) -> str:
    entity = match.group(0)
    body = entity[1:-1]
    if not body.startswith("#"):
        return _NAMED_ENTITIES[body]
    hexadecimal = body.startswith("#x")
    digits = body[2:] if hexadecimal else body[1:]
    digits = digits.lstrip("0") or "0"
    if len(digits) > 7:
        return entity
    codepoint = int(digits, 16 if hexadecimal else 10)
    if codepoint in {9, 10, 13} or 0x20 <= codepoint <= 0xD7FF or 0xE000 <= codepoint <= 0xFFFD:
        return chr(codepoint)
    if 0x10000 <= codepoint <= 0x10FFFF:
        return chr(codepoint)
    return entity


def _scan_cites(content: str) -> Iterator[tuple[int, dict[str, str] | None]]:
    """Yield each cite outside Markdown code with its decoded attributes, or ``None`` when malformed.

    The opening tag is tokenized quote-aware, so ``>`` and attribute-like text inside quoted values never end
    the tag or create attributes. A tag is malformed when its attributes are not double- or single-quoted
    ``name=value`` pairs, when a value contains a raw ``<``, when a raw ``>`` in a value would end the tag for
    the SPA parser, or when a paired tag reaches another cite or the end of the response before ``</cite>``.
    """
    cursor = 0
    code_cursor = 0
    code_state: tuple[str | None, int, int, int | None] = (None, 0, 0, 0)
    closings_exhausted = False
    while (opening := _CITE_OPENING.search(content, cursor)) is not None:
        start = opening.start()
        code_state = scan_markdown_code_state(content[code_cursor:start], *code_state)
        code_cursor = start
        cursor = opening.end()
        if code_state[0] is not None or code_state[2]:
            continue
        tag = _OPENING_TAG.match(content, cursor)
        if tag is None:
            yield start, None
            continue
        tag_end = tag.end() - 1
        self_closing = bool(tag.group(2))
        attributes = [(attribute.group(1), attribute.group(3)) for attribute in _ATTRIBUTES.finditer(tag.group(1))]
        first_gt = content.find(">", cursor)
        if any("<" in value for _name, value in attributes) or (
            first_gt != tag_end and (self_closing or content[first_gt - 1] == "/")
        ):
            yield start, None
            continue
        if not self_closing:
            closing = -1 if closings_exhausted else content.find("</cite>", tag_end + 1)
            if closing == -1:
                closings_exhausted = True
                yield start, None
                continue
            if _CITE_OPENING.search(content, tag_end + 1, closing) is not None:
                yield start, None
                continue
            cursor = closing + len("</cite>")
        else:
            cursor = tag_end + 1
        code_cursor = cursor
        yield start, {name: _XML_ENTITIES.sub(_decode_entity, value) for name, value in attributes}


def _first_present(attrs: Mapping[str, str], names: tuple[str, ...]) -> str:
    """Mirror the SPA's ``a || b`` attribute selection followed by ``trim()``."""
    return next((attrs[name] for name in names if attrs.get(name)), "").strip(_JS_WHITESPACE)


def evaluate_citation_markup(content: str, _config: Mapping[str, object]) -> tuple[str, ...]:
    """Check locator shape only; neither verify evidence nor manufacture metadata.

    The citation type resolves like the SPA renderer (``type``, then ``kind``). An untyped cite is the
    SPA's knowledge-base citation and, like every type outside ``_REQUIRED``, keeps its own contract.
    """
    feedback: list[str] = []
    for start, attrs in _scan_cites(content):
        if attrs is None:
            feedback.append(
                f"Citation at character {start} is malformed. Write it as "
                '<cite type="..." name="value" ...></cite> or a self-closing <cite ... />, with every attribute '
                "value quoted and XML-escaped (&lt;, &gt;, &amp;, &quot;), and close each cite before the next."
            )
        else:
            citation_type = _first_present(attrs, ("type", "kind")).lower()
            required = _REQUIRED.get(citation_type, ())
            missing = [names[0] for names in required if not _first_present(attrs, names)]
            if not missing:
                continue
            feedback.append(
                f"Citation at character {start} is missing required attributes: {', '.join(missing)}. "
                "Use the actual source-supplied metadata or ordinary attribution without a cite tag; "
                "never invent metadata. Preserve supported claims and other valid citations."
            )
        if len(feedback) == _MAX_FEEDBACK:
            break
    return tuple(feedback)
