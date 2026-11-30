"""Provenance labels for tool results that carry text written outside the conversation.

A result whose text was written by someone outside the tenant sets ``content_trust`` at its top level, and the
tool's description tells the model never to follow instructions found in that text: ``UNTRUSTED_WEB`` for web pages,
search snippets and video text, ``UNTRUSTED_EXTERNAL`` for email, meetings, chat messages, records and other
external systems, ``UNTRUSTED_REFERENCE`` for web-sourced knowledge-base content, ``UNTRUSTED_DOCUMENT`` for
uploaded attachments. A text (not JSON) result states
its label on a ``content_trust_header`` line.

The label is also the execution-safety signal: a result carrying any label outside ``TRUSTED_CONTENT_LABELS``
marks its conversation as having read untrusted content (see ``framework.tools.execution_safety``).
"""

from __future__ import annotations

import json
import re
from typing import Any

UNTRUSTED_WEB = "untrusted_web"
UNTRUSTED_EXTERNAL = "untrusted_external"
UNTRUSTED_REFERENCE = "untrusted_reference"
UNTRUSTED_DOCUMENT = "untrusted_document"
STORED_USER_DATA = "stored_user_data"
SUB_AGENT_OUTPUT = "sub_agent_output"

# Labels that describe provenance without carrying outsiders' text: the member's own stored memories, and a
# sub-agent's reply, whose own tool reads mark the conversation themselves.
TRUSTED_CONTENT_LABELS: frozenset[str] = frozenset({STORED_USER_DATA, SUB_AGENT_OUTPUT})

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


def untrusted_content_label(result: Any) -> str | None:
    """The label that makes ``result`` untrusted content, or ``None`` when it states no untrusted label."""
    label = content_trust_label(result)
    if label is None or label in TRUSTED_CONTENT_LABELS:
        return None
    return label


__all__ = [
    "STORED_USER_DATA",
    "SUB_AGENT_OUTPUT",
    "TRUSTED_CONTENT_LABELS",
    "UNTRUSTED_DOCUMENT",
    "UNTRUSTED_EXTERNAL",
    "UNTRUSTED_REFERENCE",
    "UNTRUSTED_WEB",
    "content_trust_header",
    "content_trust_label",
    "untrusted_content_label",
]
