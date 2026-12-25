"""Substitute fields from the authored mention template once."""

from collections.abc import Mapping
from html import escape
import re


def render_mention_template(template: str, fields: Mapping[str, object], *, escape_values: bool = False) -> str:
    def substitute(match: re.Match[str]) -> str:
        key = match[1]
        if key not in fields:
            return match[0]
        value = fields[key]
        text = "" if value is None else str(value)
        return escape(text) if escape_values else text

    return re.sub(r"\{([^{}]+)\}", substitute, template)
