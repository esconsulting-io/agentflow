"""Shared wrappers for generated model-visible context.

Prompt blocks are registered reusable prompt material. These helpers format the
other model-visible material AgentFlow generates while handling a turn or a
conversation event.
"""

from __future__ import annotations

from collections.abc import Mapping
from html import escape


def _xml_attr(value: object) -> str:
    return escape(str(value).replace("\n", " ").strip(), quote=True)


def _attrs(attrs: Mapping[str, object | None] | None) -> str:
    if not attrs:
        return ""
    rendered = [f'{key}="{_xml_attr(value)}"' for key, value in attrs.items() if value is not None and str(value)]
    return f" {' '.join(rendered)}" if rendered else ""


def _escape_closing_tags(body: str) -> str:
    # Prevent untrusted body content (past conversations, archival memory) from
    # injecting a premature ``</tag>`` that closes the wrapper. ``<\/`` still
    # parses cleanly for the LLM but is no longer a literal closing tag.
    return body.replace("</", "<\\/")


def named_context_block(name: str, body: str, attrs: Mapping[str, object | None] | None = None) -> str:
    """Render one child block inside a system context/event envelope."""
    return f"<{name}{_attrs(attrs)}>\n{_escape_closing_tags(body.strip())}\n</{name}>"


def wrap_system_context(body: str) -> str:
    """Wrap generated current-turn context."""
    return f"<system_context>\n{body.strip()}\n</system_context>"


def wrap_system_events(body: str) -> str:
    """Wrap generated durable conversation events."""
    return f"<system_events>\n{body.strip()}\n</system_events>"


def wrap_system_reminders(body: str) -> str:
    """Wrap generated current-turn reminders."""
    return f"<system_reminders>\n{body.strip()}\n</system_reminders>"


def system_context_block(name: str, body: str, attrs: Mapping[str, object | None] | None = None) -> str:
    return wrap_system_context(named_context_block(name, body, attrs))


def system_event_block(name: str, body: str, attrs: Mapping[str, object | None] | None = None) -> str:
    return wrap_system_events(named_context_block(name, body, attrs))


def system_reminder_block(name: str, body: str, attrs: Mapping[str, object | None] | None = None) -> str:
    return wrap_system_reminders(named_context_block(name, body, attrs))


def conversation_summary_event(summary_text: str) -> str:
    return system_event_block("conversation_summary", summary_text)


__all__ = [
    "conversation_summary_event",
    "named_context_block",
    "system_context_block",
    "system_event_block",
    "system_reminder_block",
    "wrap_system_context",
    "wrap_system_events",
    "wrap_system_reminders",
]
