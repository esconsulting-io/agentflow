"""
Shared rendering helpers for conversation tools.

Both ``search_past_conversations`` and ``read_conversation`` emit messages in
the same ``[seq:N | Role] ...`` shape so the agent has a consistent visual
model across the find/drill-in pair.
"""

from __future__ import annotations

from typing import Any

from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    EXECUTION_REQUEST_PART_TYPES,
    EXECUTION_RESPONSE_PART_TYPES,
)
from framework.models.enums import normalize_role

MAX_CONTEXT_CHARS = 12_000
MAX_LINE_CHARS = 700
MAX_TOOL_ARGS_CHARS = 300


def truncate(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 20:
        return text[:max_chars]
    return f"{text[: max_chars - 16].rstrip()}... (truncated)"


def stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _seq_prefix(seq: int | None) -> str:
    return f"seq:{seq}" if isinstance(seq, int) else "seq:?"


def render_message_lines(message: dict[str, Any], seq: int | None) -> list[str]:
    """Render one LLM history message into one or more ``[seq:N | Role] ...`` lines.

    ``seq`` is the underlying ``conversation_parts.seq`` of the part that
    produced this message — sourced from the rebuilder's parallel ``seq_map``
    so it tracks the real DB column, not the window index.
    """
    role = normalize_role(message.get("role"))
    content = truncate(stringify(message.get("content")).strip(), MAX_LINE_CHARS)
    prefix = _seq_prefix(seq)

    if role == "system":
        return []

    if role == "user":
        return [f"[{prefix} | User] {content}"] if content else []

    if role == "assistant":
        lines: list[str] = []
        if content:
            lines.append(f"[{prefix} | Assistant] {content}")

        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                function = tool_call.get("function")
                if not isinstance(function, dict):
                    continue
                name = truncate(stringify(function.get("name") or "tool"), 100)
                args = truncate(
                    stringify(function.get("arguments") or "{}").replace("\n", " "),
                    MAX_TOOL_ARGS_CHARS,
                )
                lines.append(f"[{prefix} | Tool:{name}] args={args}")

        return lines

    if role == "tool":
        tool_name = truncate(stringify(message.get("name") or "tool"), 100)
        if content:
            return [f"[{prefix} | ToolResult:{tool_name}] {content}"]
        return [f"[{prefix} | ToolResult:{tool_name}]"]

    if content:
        return [f"[{prefix} | {role or 'Message'}] {content}"]
    return []


def render_part_line(part: Any) -> list[str]:
    """Render a raw ``ConversationPartData`` row directly.

    Used by ``read_conversation`` which paginates over parts and doesn't go
    through the LLM-history rebuilder. Maps part types onto the same role
    surface as ``render_message_lines`` so output is consistent across both
    tools.
    """
    seq = getattr(part, "seq", None)
    seq = seq if isinstance(seq, int) else None
    prefix = _seq_prefix(seq)
    part_type = stringify(getattr(part, "part_type", None))
    content = truncate(stringify(getattr(part, "content", None)).strip(), MAX_LINE_CHARS)

    if part_type == "user":
        return [f"[{prefix} | User] {content}"] if content else []

    if part_type == AGENT_TEXT_PART_TYPE:
        return [f"[{prefix} | Assistant] {content}"] if content else []

    if part_type in EXECUTION_REQUEST_PART_TYPES:
        tool_name = truncate(stringify(getattr(part, "tool_name", None) or "tool"), 100)
        input_data = getattr(part, "input_data", None)
        args = truncate(stringify(input_data or {}).replace("\n", " "), MAX_TOOL_ARGS_CHARS)
        return [f"[{prefix} | Tool:{tool_name}] args={args}"]

    if part_type in EXECUTION_RESPONSE_PART_TYPES:
        tool_name = truncate(stringify(getattr(part, "tool_name", None) or "tool"), 100)
        if content:
            return [f"[{prefix} | ToolResult:{tool_name}] {content}"]
        return [f"[{prefix} | ToolResult:{tool_name}]"]

    # system_event, refinement_event, etc. — skip in user-facing output.
    return []
