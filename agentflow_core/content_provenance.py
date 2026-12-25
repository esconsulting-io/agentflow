"""Shared provenance labels and text headers for source documents and stored results."""

from __future__ import annotations

import json
import re
from typing import Any

UNTRUSTED_WEB = "untrusted_web"
UNTRUSTED_REFERENCE = "untrusted_reference"
UNTRUSTED_DOCUMENT = "untrusted_document"

_TEXT_HEADER_RE = re.compile(r"^\*\*Content trust:\*\* ([a-z][a-z0-9_]*)$", re.MULTILINE)


def content_trust_header(label: str) -> str:
    """The header line a text result uses to state its ``content_trust`` label."""
    return f"**Content trust:** {label}"


def content_trust_label(result: Any) -> str | None:
    """A tool result's ``content_trust`` label, if it states one.

    An object result (or its JSON text) states it at its top level; any other text result states it on a
    ``content_trust_header`` line.
    """
    if isinstance(result, str):
        if '"content_trust"' in result:
            try:
                parsed = json.loads(result)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                return content_trust_label(parsed)
        header = _TEXT_HEADER_RE.search(result)
        return header.group(1) if header else None
    trust = result.get("content_trust") if isinstance(result, dict) else None
    return trust if isinstance(trust, str) and trust else None
