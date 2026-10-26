"""Deterministic validation for the email HTML compatibility profile."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
import math
import re
from urllib.parse import urlsplit

import html5lib
import tinycss2

EMAIL_HTML_PROFILE_VERSION = "1"
_MAX_FEEDBACK = 12

_VOID_ELEMENTS = frozenset({"br", "hr", "img", "meta"})
_ALLOWED_ELEMENTS = frozenset(
    {
        "a",
        "b",
        "blockquote",
        "body",
        "br",
        "code",
        "div",
        "em",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "head",
        "hr",
        "html",
        "i",
        "img",
        "li",
        "meta",
        "ol",
        "p",
        "pre",
        "small",
        "span",
        "strong",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "title",
        "tr",
        "ul",
    }
)
_GLOBAL_ATTRIBUTES = frozenset({"aria-hidden", "aria-label", "class", "dir", "id", "lang", "style", "title"})
_ELEMENT_ATTRIBUTES: dict[str, frozenset[str]] = {
    "a": frozenset({"href", "rel", "target"}),
    "body": frozenset({"bgcolor"}),
    "img": frozenset({"align", "alt", "border", "height", "role", "src", "width"}),
    "li": frozenset({"value"}),
    "meta": frozenset({"charset", "content", "name"}),
    "ol": frozenset({"start", "type"}),
    "table": frozenset({"align", "bgcolor", "border", "cellpadding", "cellspacing", "height", "role", "width"}),
    "tbody": frozenset({"align", "bgcolor", "height", "valign"}),
    "td": frozenset({"align", "bgcolor", "colspan", "height", "rowspan", "valign", "width"}),
    "tfoot": frozenset({"align", "bgcolor", "height", "valign"}),
    "th": frozenset({"align", "bgcolor", "colspan", "height", "rowspan", "scope", "valign", "width"}),
    "thead": frozenset({"align", "bgcolor", "height", "valign"}),
    "tr": frozenset({"align", "bgcolor", "height", "valign"}),
}

_TEXT_SPACING_ELEMENTS = frozenset({"blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ol", "p", "pre", "ul"})
_PADDING_ELEMENTS = _TEXT_SPACING_ELEMENTS | {"td", "th"}
_DIMENSION_ELEMENTS = frozenset({"img", "table", "td", "th"})
_BASIC_COLORS = frozenset(
    {
        "aqua",
        "black",
        "blue",
        "fuchsia",
        "gray",
        "green",
        "lime",
        "maroon",
        "navy",
        "olive",
        "orange",
        "purple",
        "red",
        "silver",
        "teal",
        "transparent",
        "white",
        "yellow",
    }
)
_COLOR_PROPERTIES = frozenset(
    {"background-color", "color", "border-color"}
    | {f"border-{side}-color" for side in ("top", "right", "bottom", "left")}
)
_BORDER_STYLE_PROPERTIES = frozenset(
    {"border-style"} | {f"border-{side}-style" for side in ("top", "right", "bottom", "left")}
)
_BORDER_WIDTH_PROPERTIES = frozenset(
    {"border-width"} | {f"border-{side}-width" for side in ("top", "right", "bottom", "left")}
)
_MARGIN_PROPERTIES = frozenset({"margin", "margin-top", "margin-right", "margin-bottom", "margin-left"})
_PADDING_PROPERTIES = frozenset({"padding", "padding-top", "padding-right", "padding-bottom", "padding-left"})
_MULTI_VALUE_PROPERTIES = frozenset({"border-color", "border-style", "border-width", "margin", "padding"})
_ALLOWED_CSS_PROPERTIES = frozenset(
    {
        "background-color",
        "border-collapse",
        "border-spacing",
        "color",
        "display",
        "font-family",
        "font-size",
        "font-style",
        "font-weight",
        "height",
        "line-height",
        "list-style-position",
        "list-style-type",
        "text-align",
        "text-decoration",
        "vertical-align",
        "white-space",
        "width",
    }
    | _COLOR_PROPERTIES
    | _BORDER_STYLE_PROPERTIES
    | _BORDER_WIDTH_PROPERTIES
    | _MARGIN_PROPERTIES
    | _PADDING_PROPERTIES
)
_CSS_KEYWORD_VALUES = {
    "border-collapse": frozenset({"collapse", "separate"}),
    "display": frozenset({"block", "inline", "inline-block", "none", "table", "table-cell", "table-row"}),
    "font-style": frozenset({"italic", "normal", "oblique"}),
    "font-weight": frozenset(
        {"bold", "bolder", "lighter", "normal", "100", "200", "300", "400", "500", "600", "700", "800", "900"}
    ),
    "list-style-position": frozenset({"inside", "outside"}),
    "list-style-type": frozenset(
        {"circle", "decimal", "disc", "lower-alpha", "lower-roman", "none", "square", "upper-alpha", "upper-roman"}
    ),
    "text-align": frozenset({"center", "justify", "left", "right"}),
    "text-decoration": frozenset({"line-through", "none", "underline"}),
    "vertical-align": frozenset({"baseline", "bottom", "middle", "sub", "super", "text-bottom", "text-top", "top"}),
    "white-space": frozenset({"normal", "nowrap", "pre", "pre-line", "pre-wrap"}),
}
_SPECIAL_ATTRIBUTES = frozenset({"alt", "charset", "content", "href", "name", "role", "src"})
_LINK_SCHEMES = frozenset({"https", "mailto", "tel"})
_IMAGE_SCHEMES = frozenset({"https"})


@dataclass(frozen=True, slots=True)
class _Violation:
    key: str
    message: str


@dataclass(frozen=True, slots=True)
class _StartTag:
    tag: str
    attrs: tuple[tuple[str, str | None], ...]
    parent: str | None
    line: int
    column: int


def _location(line: int, column: int) -> str:
    return f"line {line}, column {column + 1}"


def _message(detail: str, line: int, column: int) -> str:
    return f"[email-html/v{EMAIL_HTML_PROFILE_VERSION}] {detail} ({_location(line, column)})."


class _SourceScanner(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.violations: list[_Violation] = []
        self.start_tags: list[_StartTag] = []
        self.stack: list[tuple[str, int, int]] = []
        self.doctypes = 0
        self.html_starts = 0
        self.head_starts = 0
        self.body_starts = 0
        self.html_closed = False

    def _add(self, key: str, detail: str, line: int | None = None, column: int | None = None) -> None:
        if line is None or column is None:
            line, column = self.getpos()
        self.violations.append(_Violation(key, _message(detail, line, column)))

    def handle_decl(self, decl: str) -> None:
        line, column = self.getpos()
        self.doctypes += 1
        if decl.strip().lower() != "doctype html":
            self._add(
                "doctype:invalid", "The document must use the exact HTML5 doctype `<!doctype html>`", line, column
            )
        if self.html_starts:
            self._add("doctype:order", "The HTML5 doctype must appear before the html root", line, column)

    def unknown_decl(self, _data: str) -> None:
        self._add("declaration:unknown", "Unknown declarations are not allowed")

    def handle_comment(self, _data: str) -> None:
        self._add("comment", "HTML comments are not allowed")

    def handle_pi(self, _data: str) -> None:
        self._add("processing-instruction", "Processing instructions are not allowed")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._handle_start(tag, attrs, self_closing=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._handle_start(tag, attrs, self_closing=True)

    def _handle_start(self, tag: str, attrs: list[tuple[str, str | None]], *, self_closing: bool) -> None:
        line, column = self.getpos()
        parent = self.stack[-1][0] if self.stack else None
        self.start_tags.append(_StartTag(tag, tuple(attrs), parent, line, column))
        if tag == "html":
            self.html_starts += 1
            if self.stack or self.html_closed:
                self._add("root:multiple", "The response must contain exactly one html root", line, column)
        elif not self.stack or self.stack[0][0] != "html":
            self._add(f"outside-root:{tag}", f"Element <{tag}> appears outside the html root", line, column)

        if tag == "head":
            self.head_starts += 1
            if parent != "html" or self.body_starts:
                self._add(
                    "head:placement", "The head must be the first document section directly inside html", line, column
                )
        elif tag == "body":
            self.body_starts += 1
            if parent != "html" or self.head_starts != 1:
                self._add("body:placement", "The body must follow one head directly inside html", line, column)
        elif parent == "html" and tag not in {"head", "body"}:
            self._add(f"root-child:{tag}", f"Element <{tag}> cannot be a direct child of html", line, column)
        elif parent == "head" and tag not in {"meta", "title"}:
            self._add(f"head-child:{tag}", f"Element <{tag}> is not allowed inside head", line, column)

        if self_closing and tag not in _VOID_ELEMENTS:
            self._add(f"self-closing:{tag}", f"Non-void element <{tag}> cannot be self-closing", line, column)
        if tag not in _VOID_ELEMENTS:
            self.stack.append((tag, line, column))

    def handle_endtag(self, tag: str) -> None:
        line, column = self.getpos()
        if tag in _VOID_ELEMENTS:
            self._add(f"void-end:{tag}", f"Void element <{tag}> cannot have an end tag", line, column)
            return
        if not self.stack:
            self._add(f"end-without-start:{tag}", f"End tag </{tag}> has no matching start tag", line, column)
            return
        expected = self.stack[-1][0]
        if expected != tag:
            self._add(
                f"misnested:{tag}:{expected}",
                f"Source end tag </{tag}> is misnested; </{expected}> must close first",
                line,
                column,
            )
            return
        self.stack.pop()
        if tag == "html":
            self.html_closed = True

    def handle_data(self, data: str) -> None:
        if data.strip() and (not self.stack or self.stack[0][0] != "html"):
            line, column = self.getpos()
            self._add("text:outside-root", "Non-whitespace content appears outside the html root", line, column)

    def finish(self) -> None:
        for tag, line, column in reversed(self.stack):
            self._add(f"unclosed:{tag}", f"Start tag <{tag}> is not explicitly closed", line, column)
        if self.doctypes != 1:
            self._add("doctype:count", "The response must contain exactly one HTML5 doctype", 1, 0)
        if self.html_starts != 1:
            self._add("html:count", "The response must contain exactly one html root", 1, 0)
        if self.head_starts != 1:
            self._add("head:count", "The html root must contain exactly one head", 1, 0)
        if self.body_starts != 1:
            self._add("body:count", "The html root must contain exactly one body", 1, 0)


def _attrs_dict(tag: _StartTag, violations: list[_Violation]) -> dict[str, str]:
    result: dict[str, str] = {}
    for name, value in tag.attrs:
        if name in result:
            violations.append(
                _Violation(
                    f"attribute:duplicate:{tag.tag}:{name}",
                    _message(f"Element <{tag.tag}> contains duplicate attribute `{name}`", tag.line, tag.column),
                )
            )
            continue
        result[name] = "" if value is None else value
    return result


def _integer(value: str, *, minimum: int = 0, maximum: int | None = None) -> bool:
    if not re.fullmatch(r"[0-9]+", value):
        return False
    try:
        parsed = int(value)
    except ValueError:
        return False
    return parsed >= minimum and (maximum is None or parsed <= maximum)


def _dimension(value: str, *, allow_percent: bool = True) -> bool:
    if _integer(value, minimum=1):
        return True
    return allow_percent and value.endswith("%") and _integer(value[:-1], minimum=1, maximum=100)


def _is_color_token(token: object) -> bool:
    token_type = getattr(token, "type", None)
    if token_type == "ident":
        return str(getattr(token, "value", "")).lower() in _BASIC_COLORS
    if token_type == "hash":
        value = str(getattr(token, "value", ""))
        return len(value) in {3, 4, 6, 8} and bool(re.fullmatch(r"[0-9a-fA-F]+", value))
    if token_type == "function" and str(getattr(token, "lower_name", "")) in {"rgb", "rgba"}:
        name = str(token.lower_name)
        arguments = [item for item in token.arguments if getattr(item, "type", None) != "whitespace"]
        expected = 5 if name == "rgb" else 7
        if len(arguments) != expected or any(arguments[index].value != "," for index in range(1, expected, 2)):
            return False
        values = [arguments[index] for index in range(0, expected, 2)]
        if any(getattr(item, "type", None) != "number" for item in values):
            return False
        channels = [float(item.value) for item in values[:3]]
        alpha = float(values[3].value) if name == "rgba" else 1.0
        return all(0 <= item <= 255 for item in channels) and 0 <= alpha <= 1
    return False


def _tokens(value: list[object]) -> list[object]:
    return [token for token in value if getattr(token, "type", None) != "whitespace"]


def _keyword_tokens(tokens: list[object], allowed: frozenset[str], *, maximum: int = 1) -> bool:
    return 1 <= len(tokens) <= maximum and all(
        getattr(token, "type", None) == "ident" and str(getattr(token, "value", "")).lower() in allowed
        for token in tokens
    )


def _length_token(token: object, *, units: frozenset[str] = frozenset({"px", "%"}), allow_auto: bool = False) -> bool:
    token_type = getattr(token, "type", None)
    if allow_auto and token_type == "ident" and str(getattr(token, "value", "")).lower() == "auto":
        return True
    if token_type == "number":
        value = float(token.value)
        return math.isfinite(value) and value == 0
    if token_type == "percentage":
        value = float(token.value)
        return "%" in units and math.isfinite(value) and value >= 0
    if token_type == "dimension":
        value = float(token.value)
        return str(getattr(token, "lower_unit", "")) in units and math.isfinite(value) and value >= 0
    return False


def _valid_css_value(property_name: str, value: list[object]) -> bool:
    tokens = _tokens(value)
    if not tokens:
        return False
    if property_name in _COLOR_PROPERTIES:
        maximum = 4 if property_name in _MULTI_VALUE_PROPERTIES else 1
        return 1 <= len(tokens) <= maximum and all(_is_color_token(token) for token in tokens)
    if property_name in _BORDER_STYLE_PROPERTIES:
        maximum = 4 if property_name in _MULTI_VALUE_PROPERTIES else 1
        return _keyword_tokens(tokens, frozenset({"none", "solid", "dashed", "dotted", "double"}), maximum=maximum)
    if property_name in _BORDER_WIDTH_PROPERTIES:
        maximum = 4 if property_name in _MULTI_VALUE_PROPERTIES else 1
        return 1 <= len(tokens) <= maximum and all(
            _length_token(token, units=frozenset({"px"}))
            or (getattr(token, "type", None) == "ident" and str(token.value).lower() in {"thin", "medium", "thick"})
            for token in tokens
        )
    if property_name in _MARGIN_PROPERTIES | _PADDING_PROPERTIES:
        maximum = 4 if property_name in _MULTI_VALUE_PROPERTIES else 1
        return 1 <= len(tokens) <= maximum and all(
            _length_token(token, allow_auto=property_name in _MARGIN_PROPERTIES) for token in tokens
        )
    if property_name in {"width", "height"}:
        return len(tokens) == 1 and _length_token(tokens[0], allow_auto=True)
    if property_name == "font-size":
        return len(tokens) == 1 and (
            _length_token(tokens[0], units=frozenset({"px", "em"}))
            or _keyword_tokens(tokens, frozenset({"small", "medium", "large"}))
        )
    if property_name == "line-height":
        if len(tokens) != 1:
            return False
        token = tokens[0]
        return (
            _length_token(token, units=frozenset({"px", "em"}))
            or (
                getattr(token, "type", None) == "number"
                and math.isfinite(float(token.value))
                and float(token.value) >= 0
            )
            or _keyword_tokens(tokens, frozenset({"normal"}))
        )
    if property_name == "border-spacing":
        return 1 <= len(tokens) <= 2 and all(_length_token(token, units=frozenset({"px"})) for token in tokens)
    if property_name == "font-family":
        families: list[list[object]] = [[]]
        for token in tokens:
            if getattr(token, "type", None) == "literal" and getattr(token, "value", None) == ",":
                families.append([])
            else:
                families[-1].append(token)
        return all(
            family
            and (
                (len(family) == 1 and getattr(family[0], "type", None) == "string")
                or all(getattr(token, "type", None) == "ident" for token in family)
            )
            for family in families
        )
    if property_name == "font-weight" and len(tokens) == 1 and getattr(tokens[0], "type", None) == "number":
        return str(int(tokens[0].value)) in _CSS_KEYWORD_VALUES[property_name] and float(tokens[0].value).is_integer()
    return _keyword_tokens(tokens, _CSS_KEYWORD_VALUES.get(property_name, frozenset()))


def _validate_css(tag: _StartTag, style: str, violations: list[_Violation]) -> None:
    declarations = tinycss2.parse_declaration_list(style, skip_comments=False, skip_whitespace=True)
    for declaration in declarations:
        declaration_type = getattr(declaration, "type", None)
        if declaration_type == "comment":
            violations.append(_Violation("css:comment", _message("CSS comments are not allowed", tag.line, tag.column)))
            continue
        if declaration_type == "error":
            violations.append(
                _Violation("css:parse", _message("The style attribute contains invalid CSS", tag.line, tag.column))
            )
            continue
        if declaration_type != "declaration":
            violations.append(_Violation("css:at-rule", _message("CSS at-rules are not allowed", tag.line, tag.column)))
            continue
        property_name = declaration.lower_name
        if declaration.important:
            violations.append(
                _Violation(
                    f"css:important:{property_name}",
                    _message(f"CSS property `{property_name}` cannot use `!important`", tag.line, tag.column),
                )
            )
            continue
        if property_name not in _ALLOWED_CSS_PROPERTIES:
            violations.append(
                _Violation(
                    f"css:property:{property_name}",
                    _message(f"CSS property `{property_name}` is not allowed", tag.line, tag.column),
                )
            )
            continue
        if property_name in _MARGIN_PROPERTIES and tag.tag not in _TEXT_SPACING_ELEMENTS:
            violations.append(
                _Violation(
                    f"css:placement:{property_name}:{tag.tag}",
                    _message(f"CSS property `{property_name}` is not allowed on <{tag.tag}>", tag.line, tag.column),
                )
            )
            continue
        if property_name in _PADDING_PROPERTIES and tag.tag not in _PADDING_ELEMENTS:
            violations.append(
                _Violation(
                    f"css:placement:{property_name}:{tag.tag}",
                    _message(f"CSS property `{property_name}` is not allowed on <{tag.tag}>", tag.line, tag.column),
                )
            )
            continue
        if property_name in {"width", "height"} and tag.tag not in _DIMENSION_ELEMENTS:
            violations.append(
                _Violation(
                    f"css:placement:{property_name}:{tag.tag}",
                    _message(f"CSS property `{property_name}` is not allowed on <{tag.tag}>", tag.line, tag.column),
                )
            )
            continue
        forbidden_function = next(
            (
                str(token.lower_name)
                for token in declaration.value
                if getattr(token, "type", None) == "function" and str(token.lower_name) not in {"rgb", "rgba"}
            ),
            None,
        )
        if forbidden_function is not None:
            violations.append(
                _Violation(
                    f"css:function:{forbidden_function}",
                    _message(f"CSS function `{forbidden_function}` is not allowed", tag.line, tag.column),
                )
            )
            continue
        if not _valid_css_value(property_name, declaration.value):
            violations.append(
                _Violation(
                    f"css:value:{property_name}",
                    _message(f"CSS property `{property_name}` has a value outside profile v1", tag.line, tag.column),
                )
            )


def _valid_url(value: str, schemes: frozenset[str]) -> bool:
    if any(ord(character) <= 0x20 or ord(character) == 0x7F for character in value):
        return False
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return False
    scheme = parsed.scheme
    if scheme not in schemes or parsed.username is not None or parsed.password is not None:
        return False
    if scheme == "https":
        return bool(parsed.hostname)
    return bool(parsed.path)


def _valid_basic_attribute(tag: str, name: str, value: str) -> bool:
    if name == "dir":
        return value.lower() in {"ltr", "rtl"}
    if name == "aria-hidden":
        return value.lower() in {"false", "true"}
    if name in {"aria-label", "class", "id", "lang", "title"}:
        return bool(value.strip())
    if name == "align":
        allowed = {"center", "left", "right"}
        if tag == "img":
            allowed |= {"bottom", "middle", "top"}
        return value.lower() in allowed
    if name == "valign":
        return value.lower() in {"baseline", "bottom", "middle", "top"}
    if name in {"width", "height"}:
        return _dimension(value, allow_percent=name == "width")
    if name in {"border", "cellpadding", "cellspacing"}:
        return _integer(value)
    if name == "colspan":
        return _integer(value, minimum=1, maximum=1000)
    if name == "rowspan":
        return _integer(value, maximum=65534)
    if name == "scope":
        return value.lower() in {"col", "colgroup", "row", "rowgroup"}
    if name == "type" and tag == "ol":
        return value in {"1", "A", "I", "a", "i"}
    if name in {"start", "value"}:
        return bool(re.fullmatch(r"-?[0-9]+", value))
    if name == "target":
        return value.lower() == "_blank"
    if name == "rel":
        tokens = value.lower().split()
        return bool(tokens) and len(tokens) == len(set(tokens)) and set(tokens) <= {"noopener", "noreferrer"}
    if name == "bgcolor":
        parsed = tinycss2.parse_component_value_list(value)
        tokens = _tokens(parsed)
        return len(tokens) == 1 and _is_color_token(tokens[0])
    return True


def _validate_start_tags(scanner: _SourceScanner, violations: list[_Violation]) -> None:
    charset_count = 0
    viewport_count = 0
    for tag in scanner.start_tags:
        if tag.tag not in _ALLOWED_ELEMENTS:
            violations.append(
                _Violation(
                    f"element:{tag.tag}",
                    _message(f"Element <{tag.tag}> is not allowed", tag.line, tag.column),
                )
            )
        attrs = _attrs_dict(tag, violations)
        allowed = _GLOBAL_ATTRIBUTES | _ELEMENT_ATTRIBUTES.get(tag.tag, frozenset())
        for name, value in attrs.items():
            if name.startswith("on") or name.startswith("data-") or ":" in name or name not in allowed:
                violations.append(
                    _Violation(
                        f"attribute:{tag.tag}:{name}",
                        _message(f"Attribute `{name}` is not allowed on <{tag.tag}>", tag.line, tag.column),
                    )
                )
                continue
            if name == "style":
                _validate_css(tag, value, violations)
            elif name not in _SPECIAL_ATTRIBUTES and not _valid_basic_attribute(tag.tag, name, value):
                violations.append(
                    _Violation(
                        f"attribute-value:{tag.tag}:{name}",
                        _message(
                            f"Attribute `{name}` on <{tag.tag}> has a value outside profile v1", tag.line, tag.column
                        ),
                    )
                )

        if tag.tag == "meta":
            if tag.parent != "head":
                violations.append(
                    _Violation(
                        "meta:placement",
                        _message("The meta element is only allowed inside head", tag.line, tag.column),
                    )
                )
                continue
            lowered = {name: value.strip().lower() for name, value in attrs.items()}
            if set(lowered) == {"charset"} and lowered["charset"] == "utf-8":
                charset_count += 1
            elif set(lowered) == {"name", "content"} and lowered == {
                "name": "viewport",
                "content": "width=device-width, initial-scale=1.0",
            }:
                viewport_count += 1
            else:
                violations.append(
                    _Violation(
                        "meta:unsupported",
                        _message(
                            "The meta element is not an approved charset or viewport declaration", tag.line, tag.column
                        ),
                    )
                )
        elif tag.tag == "title" and tag.parent != "head":
            violations.append(
                _Violation(
                    "title:placement",
                    _message("The title element is only allowed inside head", tag.line, tag.column),
                )
            )
        elif tag.tag == "table" and attrs.get("role", "").lower() != "presentation":
            violations.append(
                _Violation("table:role", _message('Every table must declare role="presentation"', tag.line, tag.column))
            )
        elif tag.tag == "a":
            href = attrs.get("href")
            if href is None or not _valid_url(href, _LINK_SCHEMES):
                violations.append(
                    _Violation(
                        "url:a:href",
                        _message("Attribute `href` on <a> must use an approved absolute URL", tag.line, tag.column),
                    )
                )
        elif tag.tag == "img":
            src = attrs.get("src")
            alt = attrs.get("alt")
            role = attrs.get("role")
            if src is None or not _valid_url(src, _IMAGE_SCHEMES):
                violations.append(
                    _Violation(
                        "url:img:src",
                        _message("Attribute `src` on <img> must use an absolute HTTPS URL", tag.line, tag.column),
                    )
                )
            if alt is None:
                violations.append(
                    _Violation("img:alt:missing", _message("Every image must declare `alt`", tag.line, tag.column))
                )
            elif not alt and role != "presentation":
                violations.append(
                    _Violation(
                        "img:alt:decorative",
                        _message('An image with empty `alt` must declare role="presentation"', tag.line, tag.column),
                    )
                )
            elif alt and role == "presentation":
                violations.append(
                    _Violation(
                        "img:alt:semantic",
                        _message("A presentational image must use empty `alt`", tag.line, tag.column),
                    )
                )
            if role is not None and role != "presentation":
                violations.append(
                    _Violation(
                        "img:role",
                        _message("Attribute `role` on <img> may only be `presentation`", tag.line, tag.column),
                    )
                )

    if charset_count != 1:
        violations.append(
            _Violation(
                "meta:charset-count", _message('The head must contain exactly one `<meta charset="utf-8">`', 1, 0)
            )
        )
    if viewport_count > 1:
        violations.append(
            _Violation(
                "meta:viewport-count", _message("The head may contain at most one approved viewport meta element", 1, 0)
            )
        )


def _deduplicated_feedback(violations: list[_Violation]) -> tuple[str, ...]:
    unique: list[_Violation] = []
    seen: set[str] = set()
    for violation in violations:
        if violation.key in seen:
            continue
        seen.add(violation.key)
        unique.append(violation)
    feedback = [item.message for item in unique[:_MAX_FEEDBACK]]
    omitted = len(unique) - _MAX_FEEDBACK
    if omitted > 0:
        feedback.append(f"[email-html/v{EMAIL_HTML_PROFILE_VERSION}] {omitted} additional violation(s) omitted.")
    return tuple(feedback)


def evaluate_email_html(content: str, config: Mapping[str, object]) -> tuple[str, ...]:
    """Return deterministic profile-v1 violations for a completed response."""
    if config:
        raise ValueError("email_html_compatibility does not accept configuration")

    scanner = _SourceScanner()
    scanner.feed(content)
    scanner.close()
    scanner.finish()
    violations = list(scanner.violations)

    parser = html5lib.HTMLParser(strict=False, namespaceHTMLElements=True)
    root = parser.parse(content)
    for (line, column), code, _details in parser.errors:
        violations.append(
            _Violation(
                f"html5:{code}",
                _message(f"HTML5 parse error `{code}` must be corrected", line, max(column - 1, 0)),
            )
        )
    if root.tag != "{http://www.w3.org/1999/xhtml}html":
        violations.append(_Violation("tree:root", _message("The parsed document root must be html", 1, 0)))

    _validate_start_tags(scanner, violations)
    return _deduplicated_feedback(violations)
