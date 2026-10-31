"""Optional final-response locator validation for the canonical citation types."""

from collections.abc import Iterator, Mapping
import re

from framework.artifacts.markers import scan_markdown_code_state

_ATTRIBUTES = re.compile(r"(?<!\w)(\w+)=(['\"])((?:(?!\2)[^\n\r\u2028\u2029])*)\2", re.ASCII)
_XML_ENTITIES = re.compile(r"&(?:quot|apos|lt|gt|amp|#(?:[0-9]+|x[0-9a-fA-F]+));")
_NAMED_ENTITIES = {"quot": '"', "apos": "'", "lt": "<", "gt": ">", "amp": "&"}
# ECMAScript trim / regex whitespace, as used by the SPA citation parser.
_JS_WHITESPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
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


def _complete_cites(content: str) -> Iterator[tuple[int, int, str]]:
    """Find the SPA's complete cite shapes with forward-only, disjoint searches."""
    cursor = 0
    code_cursor = 0
    code_state: tuple[str | None, int, int] = (None, 0, 0)
    no_more_closings = False
    while (start := content.find("<cite", cursor)) != -1:
        code_state = scan_markdown_code_state(content[code_cursor:start], *code_state)
        code_cursor = start
        boundary = start + 5
        if code_state[0] is not None or code_state[2]:
            cursor = boundary
            continue
        if boundary == len(content):
            return
        next_char = content[boundary]
        if next_char not in _JS_WHITESPACE and next_char != ">" and not content.startswith("/>", boundary):
            cursor = boundary
            continue
        opening_end = content.find(">", boundary)
        if opening_end == -1:
            return
        opening = content[start : opening_end + 1]
        if opening.endswith("/>"):
            cursor = opening_end + 1
            code_cursor = cursor
            yield start, cursor, opening
        elif no_more_closings:
            cursor = opening_end + 1
        else:
            closing = content.find("</cite>", opening_end + 1)
            if closing == -1:
                no_more_closings = True
                cursor = opening_end + 1
            else:
                cursor = closing + len("</cite>")
                code_cursor = cursor
                yield start, cursor, opening


def _first_present(attrs: Mapping[str, str], names: tuple[str, ...]) -> str:
    """Mirror the SPA's ``a || b`` attribute selection followed by ``trim()``."""
    return next((attrs[name] for name in names if attrs.get(name)), "").strip(_JS_WHITESPACE)


def evaluate_citation_markup(content: str, _config: Mapping[str, object]) -> tuple[str, ...]:
    """Check locator shape only; neither verify evidence nor manufacture metadata.

    The citation type resolves like the SPA renderer (``type``, then ``kind``). An untyped cite is the
    SPA's knowledge-base citation and, like every type outside ``_REQUIRED``, keeps its own contract.
    """
    feedback: list[str] = []
    for start, _end, opening in _complete_cites(content):
        attrs = {
            attribute.group(1): _XML_ENTITIES.sub(_decode_entity, attribute.group(3))
            for attribute in _ATTRIBUTES.finditer(opening)
        }
        citation_type = _first_present(attrs, ("type", "kind")).lower()
        required = _REQUIRED.get(citation_type, ())
        missing = [names[0] for names in required if not _first_present(attrs, names)]
        if missing:
            feedback.append(
                f"Citation at character {start} is missing required attributes: {', '.join(missing)}. "
                "Use the actual source-supplied metadata or ordinary attribution without a cite tag; "
                "never invent metadata. Preserve supported claims and other valid citations."
            )
            if len(feedback) == _MAX_FEEDBACK:
                break
    return tuple(feedback)
