"""Allowlist validation for the user's chat background CSS.

The SPA paints ``appearance.chatBackgroundCss`` straight into the chat surface's style, so any value that could load
a resource (``url()``, ``image-set()``, ``@import``, escapes that spell them) would be a zero-click remote fetch. The
value is therefore parsed against a colour-and-gradient grammar instead of being screened for known-bad tokens.
"""

import re
from typing import Final

CHAT_BACKGROUND_CSS_MAX_LENGTH: Final = 1024
CHAT_BACKGROUND_CSS_FORMAT = (
    "a CSS colour (named, hex, rgb()/rgba() or hsl()/hsla()) or a linear-, radial- or conic-gradient "
    "(optionally repeating-) built only from such colours, stop positions, angles and direction keywords"
)
_CSS_NAMED_COLORS: Final = frozenset(
    [
        "aliceblue",
        "antiquewhite",
        "aqua",
        "aquamarine",
        "azure",
        "beige",
        "bisque",
        "black",
        "blanchedalmond",
        "blue",
        "blueviolet",
        "brown",
        "burlywood",
        "cadetblue",
        "chartreuse",
        "chocolate",
        "coral",
        "cornflowerblue",
        "cornsilk",
        "crimson",
        "cyan",
        "darkblue",
        "darkcyan",
        "darkgoldenrod",
        "darkgray",
        "darkgreen",
        "darkgrey",
        "darkkhaki",
        "darkmagenta",
        "darkolivegreen",
        "darkorange",
        "darkorchid",
        "darkred",
        "darksalmon",
        "darkseagreen",
        "darkslateblue",
        "darkslategray",
        "darkslategrey",
        "darkturquoise",
        "darkviolet",
        "deeppink",
        "deepskyblue",
        "dimgray",
        "dimgrey",
        "dodgerblue",
        "firebrick",
        "floralwhite",
        "forestgreen",
        "fuchsia",
        "gainsboro",
        "ghostwhite",
        "gold",
        "goldenrod",
        "gray",
        "green",
        "greenyellow",
        "grey",
        "honeydew",
        "hotpink",
        "indianred",
        "indigo",
        "ivory",
        "khaki",
        "lavender",
        "lavenderblush",
        "lawngreen",
        "lemonchiffon",
        "lightblue",
        "lightcoral",
        "lightcyan",
        "lightgoldenrodyellow",
        "lightgray",
        "lightgreen",
        "lightgrey",
        "lightpink",
        "lightsalmon",
        "lightseagreen",
        "lightskyblue",
        "lightslategray",
        "lightslategrey",
        "lightsteelblue",
        "lightyellow",
        "lime",
        "limegreen",
        "linen",
        "magenta",
        "maroon",
        "mediumaquamarine",
        "mediumblue",
        "mediumorchid",
        "mediumpurple",
        "mediumseagreen",
        "mediumslateblue",
        "mediumspringgreen",
        "mediumturquoise",
        "mediumvioletred",
        "midnightblue",
        "mintcream",
        "mistyrose",
        "moccasin",
        "navajowhite",
        "navy",
        "oldlace",
        "olive",
        "olivedrab",
        "orange",
        "orangered",
        "orchid",
        "palegoldenrod",
        "palegreen",
        "paleturquoise",
        "palevioletred",
        "papayawhip",
        "peachpuff",
        "peru",
        "pink",
        "plum",
        "powderblue",
        "purple",
        "rebeccapurple",
        "red",
        "rosybrown",
        "royalblue",
        "saddlebrown",
        "salmon",
        "sandybrown",
        "seagreen",
        "seashell",
        "sienna",
        "silver",
        "skyblue",
        "slateblue",
        "slategray",
        "slategrey",
        "snow",
        "springgreen",
        "steelblue",
        "tan",
        "teal",
        "thistle",
        "tomato",
        "turquoise",
        "violet",
        "wheat",
        "white",
        "whitesmoke",
        "yellow",
        "yellowgreen",
        "transparent",
    ]
)
_CSS_GRADIENT_FUNCTIONS: Final = frozenset(
    f"{repeating}{kind}-gradient" for repeating in ("", "repeating-") for kind in ("linear", "radial", "conic")
)
_CSS_GRADIENT_KEYWORDS: Final = frozenset(
    {
        "to",
        "at",
        "from",
        "top",
        "bottom",
        "left",
        "right",
        "center",
        "circle",
        "ellipse",
        "closest-side",
        "closest-corner",
        "farthest-side",
        "farthest-corner",
    }
)
_CSS_HEX_COLOR = re.compile(r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
_CSS_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
_CSS_DIMENSION = re.compile(rf"{_CSS_NUMBER}(?:%|deg|grad|rad|turn|px|em|rem|vw|vh|vmin|vmax)?")
_CSS_COLOR_FUNCTION = re.compile(
    rf"(?:rgba?|hsla?)\(\s*{_CSS_DIMENSION.pattern}(?:\s*[,/]?\s*{_CSS_DIMENSION.pattern}){{2,3}}\s*\)",
    re.IGNORECASE,
)
_CSS_GRADIENT = re.compile(r"([a-z-]+)\((.*)\)", re.IGNORECASE | re.DOTALL)
_CSS_TOP_LEVEL_COMMA = re.compile(r",(?![^()]*\))")
_CSS_GRADIENT_TOKEN = re.compile(r"\s*((?:rgba?|hsla?)\([^()]*\)|[^\s(),]+)", re.IGNORECASE)


def _is_css_color(token: str) -> bool:
    return (
        token.lower() in _CSS_NAMED_COLORS
        or _CSS_HEX_COLOR.fullmatch(token) is not None
        or _CSS_COLOR_FUNCTION.fullmatch(token) is not None
    )


def _is_gradient_argument(argument: str) -> bool:
    """Whether one comma-separated gradient argument holds only colours, positions, angles and keywords."""
    position = 0
    tokens = 0
    while position < len(argument):
        if argument[position:].strip() == "":
            break
        match = _CSS_GRADIENT_TOKEN.match(argument, position)
        if match is None:
            return False
        token = match.group(1)
        if not (
            _is_css_color(token)
            or _CSS_DIMENSION.fullmatch(token) is not None
            or token.lower() in _CSS_GRADIENT_KEYWORDS
        ):
            return False
        tokens += 1
        position = match.end()
    return tokens > 0


def validate_chat_background_css(value: str) -> str:
    """Accept only a colour or a colour-only gradient, so the chat background can never fetch remote content.

    This is an allowlist parse: anything outside the colour/gradient grammar (``url()``, ``image-set()``, ``@import``,
    CSS escapes, quotes, ``var()``, other functions or declarations) is rejected. The empty string clears the setting.
    """
    if value == "":
        return value
    invalid = ValueError(f"chatBackgroundCss must be {CHAT_BACKGROUND_CSS_FORMAT}; image URLs are not allowed")
    if len(value) > CHAT_BACKGROUND_CSS_MAX_LENGTH or value != value.strip():
        raise invalid
    if _is_css_color(value):
        return value
    gradient = _CSS_GRADIENT.fullmatch(value)
    if gradient is None or gradient.group(1).lower() not in _CSS_GRADIENT_FUNCTIONS:
        raise invalid
    arguments = _CSS_TOP_LEVEL_COMMA.split(gradient.group(2))
    if not all(_is_gradient_argument(argument) for argument in arguments):
        raise invalid
    return value
