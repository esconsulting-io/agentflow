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

from typing import Any

from framework.content_provenance import content_trust_label

UNTRUSTED_WEB = "untrusted_web"
UNTRUSTED_EXTERNAL = "untrusted_external"
STORED_USER_DATA = "stored_user_data"
SUB_AGENT_OUTPUT = "sub_agent_output"

# Labels that describe provenance without carrying outsiders' text: the member's own stored memories, and a
# sub-agent's reply, whose own tool reads mark the conversation themselves.
TRUSTED_CONTENT_LABELS: frozenset[str] = frozenset({STORED_USER_DATA, SUB_AGENT_OUTPUT})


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
    "UNTRUSTED_EXTERNAL",
    "UNTRUSTED_WEB",
    "untrusted_content_label",
]
