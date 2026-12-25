"""
Utility functions for prompt building.
"""

from html import escape
import re
from typing import Any

from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()

ARTIFACT_PLACEHOLDER = "[corrupted tool-call artifact removed]"

# Leaked tool-call shape: a protocol target (``to=<tool>``, optionally
# prefixed with a channel keyword) followed within a short brace-free gap by a
# ``json {`` payload marker. Both halves are required — a lone ``to=...`` in
# prose (e.g. an email address query param) or a lone ``json {`` (e.g. code
# discussion) never matches. The target charset and channel prefixes mirror
# ``framework.llm.stream_protocol._TOOL_CALL_PROTOCOL_TARGET_RE`` so request-
# time detection and history sanitization agree on what a leak looks like.
_TOOL_CALL_PROTOCOL_LEAK_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:(?:analysis|assistant|commentary|final)\s+)?"
    r"to=[A-Za-z_][A-Za-z0-9_.-]{0,127}"
    r"[^{}\n]{0,100}?json\s*\{",
    re.IGNORECASE,
)
_LEAK_PAYLOAD_SCAN_LIMIT_CHARS = 2_000


def _leak_payload_end(text: str, open_brace_index: int) -> int:
    """Return the end index of a leaked JSON payload opening at ``open_brace_index``.

    Consumes a brace-balanced span when one closes within the scan limit on
    the same line. Leaked payloads are frequently truncated mid-string, so an
    unbalanced payload consumes through end of line (or end of text).
    """
    depth = 0
    limit = min(len(text), open_brace_index + _LEAK_PAYLOAD_SCAN_LIMIT_CHARS)
    for index in range(open_brace_index, limit):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
        elif char == "\n":
            break
    newline = text.find("\n", open_brace_index, limit)
    return len(text) if newline == -1 else newline


def _scrub_tool_call_protocol_leaks(text: str) -> str:
    pieces: list[str] = []
    cursor = 0
    for match in _TOOL_CALL_PROTOCOL_LEAK_RE.finditer(text):
        if match.start() < cursor:
            continue
        pieces.append(text[cursor : match.start()])
        pieces.append(ARTIFACT_PLACEHOLDER)
        cursor = _leak_payload_end(text, match.end() - 1)
    if not pieces:
        return text
    pieces.append(text[cursor:])
    return "".join(pieces)


def sanitize_assistant_artifacts(text: str) -> str:
    """Scrub leaked tool-call protocol syntax from assistant text.

    Request-time LLM validation rejects new public-text ``to=<tool>`` leaks
    against the active tool catalog. This function is the narrower persisted
    history quarantine: it prevents already-stored assistant text from being
    laundered into conversation summaries, past-conversation recall blocks, or
    flattened histories. Each leaked protocol span is replaced with
    ``ARTIFACT_PLACEHOLDER``.

    Precision contract: a lone ``to=...`` token, a lone ``json {`` payload, or
    unrelated non-ASCII text is never touched — removal requires the combined
    target+payload shape. Call sites apply this to assistant-authored text
    only, never to user content or tool results.
    """
    if not text:
        return text
    sanitized = text
    protocol_scrubbed = False
    if "to=" in text.lower():
        sanitized = _scrub_tool_call_protocol_leaks(text)
        protocol_scrubbed = sanitized != text

    if protocol_scrubbed:
        logger.warning(
            "Scrubbed leaked tool-call artifacts from assistant text",
            event="prompt.sanitize.assistant_artifacts_scrubbed",
            data={
                "scrubbed_spans": max(1, sanitized.count(ARTIFACT_PLACEHOLDER) - text.count(ARTIFACT_PLACEHOLDER)),
                "original_chars": len(text),
                "sanitized_chars": len(sanitized),
            },
        )
    return sanitized


def xml_attr(value: Any) -> str:
    """Escape a value for use as a model-visible XML-like attribute.

    Drops newlines (collapsed to spaces), strips surrounding whitespace, and
    HTML-escapes quotes/ampersands so the rendered attribute round-trips
    through XML parsers.

    ``None`` renders as the empty string. Other falsy primitives — ``False``,
    ``0``, ``0.0`` — render via ``str(value)`` (``"False"`` / ``"0"`` / ``"0.0"``).
    Silently substituting those for ``""`` would lose meaningful state on
    context attributes (e.g. ``active="False"``, ``count="0"``).
    """
    if value is None:
        return ""
    return escape(str(value).replace("\n", " ").strip(), quote=True)


def format_conversation_history(messages: list[dict[str, Any]], max_messages: int = 10) -> str:
    """
    Format conversation history for inclusion in prompts.

    Assistant tool calls render as bracketed descriptions (tool name only, no
    arguments) so downstream prompts see what the assistant did without being
    handed an imitable tool-call transcript. Assistant text is scrubbed of
    leaked tool-call artifacts via :func:`sanitize_assistant_artifacts`.

    Args:
        messages: List of message dictionaries with 'role' and 'content' keys.
        max_messages: Maximum number of messages to include.

    Returns:
        Formatted string representation of the conversation.
    """
    if not messages:
        return ""

    # Take the last N messages
    recent = messages[-max_messages:] if len(messages) > max_messages else messages

    lines = []
    for msg in recent:
        role = msg.get("role", "unknown")
        content = msg.get("content", "")
        if content is None:
            # Assistant tool-call messages legitimately carry ``content: None``.
            content = ""

        # Handle different content formats
        if isinstance(content, list):
            # Multi-part content (e.g., with images)
            text_parts = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    text_parts.append(part.get("text", ""))
                elif isinstance(part, str):
                    text_parts.append(part)
            content = " ".join(text_parts)

        if role == "assistant":
            content = sanitize_assistant_artifacts(content)

        # Truncate very long messages
        if len(content) > 500:
            content = content[:500] + "..."

        # Format based on role
        if role == "user":
            lines.append(f"User: {content}")
        elif role == "assistant":
            invoked: list[str] = []
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    if not isinstance(tool_call, dict):
                        continue
                    function = tool_call.get("function")
                    name = function.get("name") if isinstance(function, dict) else None
                    if isinstance(name, str) and name:
                        invoked.append(name)
            for name in invoked:
                lines.append(f'[assistant invoked tool "{name}" — arguments omitted]')
            if content or not invoked:
                lines.append(f"Assistant: {content}")
        elif role == "system":
            lines.append(f"[System]: {content}")
        elif role == "tool":
            tool_name = msg.get("name", "tool")
            lines.append(f"[Tool {tool_name}]: {content[:200]}...")
        else:
            lines.append(f"{role}: {content}")

    return "\n".join(lines)


__all__ = [
    "ARTIFACT_PLACEHOLDER",
    "format_conversation_history",
    "sanitize_assistant_artifacts",
    "xml_attr",
]
