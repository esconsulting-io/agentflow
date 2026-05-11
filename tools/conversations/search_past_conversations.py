"""
Search past conversations and return one reconstructed context block.
"""

from __future__ import annotations

import re
from typing import Any

from framework.context.tool_context import get_agent_id, get_user_id
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import normalize_role
from framework.services.conversation_service import DAY_AT_A_GLANCE_SOURCE, ConversationService
from tools.conversations._render import (
    MAX_CONTEXT_CHARS,
    render_message_lines,
    stringify,
    truncate,
)

logger = get_logger()

_SEARCH_LIMIT = 6
_MAX_MATCHES = 3
_MESSAGE_WINDOW = 5
_EMPTY_CONTEXT = "No relevant prior conversation context found."


def _tokenize_query(query: str) -> list[str]:
    return [token for token in re.split(r"[^a-z0-9]+", query.lower()) if len(token) >= 3]


def _message_search_text(message: dict[str, Any]) -> str:
    parts: list[str] = []
    content = stringify(message.get("content")).strip()
    if content:
        parts.append(content)

    role = normalize_role(message.get("role"))
    if role == "tool":
        name = stringify(message.get("name")).strip()
        if name:
            parts.append(name)

    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function")
            if not isinstance(function, dict):
                continue
            fn_name = stringify(function.get("name")).strip()
            fn_args = stringify(function.get("arguments")).strip()
            if fn_name:
                parts.append(fn_name)
            if fn_args:
                parts.append(fn_args)

    return " ".join(parts).lower()


def _find_anchor_index(
    history: list[dict[str, Any]],
    query_lower: str,
    query_tokens: list[str],
) -> int:
    best_index = len(history) - 1
    best_score = -1

    for index, message in enumerate(history):
        haystack = _message_search_text(message)
        if not haystack:
            continue

        score = 0
        if query_lower in haystack:
            score += 100
        for token in query_tokens:
            if token in haystack:
                score += 3

        if score > best_score:
            best_score = score
            best_index = index

    return best_index


def _is_assistant_tool_call(message: dict[str, Any]) -> bool:
    if normalize_role(message.get("role")) != "assistant":
        return False
    tool_calls = message.get("tool_calls")
    return isinstance(tool_calls, list) and len(tool_calls) > 0


def _expand_tool_boundaries(
    history: list[dict[str, Any]],
    start: int,
    end: int,
) -> tuple[int, int]:
    # If window starts in tool results, back up to include the assistant tool-call message.
    while start > 0 and normalize_role(history[start].get("role")) == "tool":
        start -= 1

    # If window ends in the middle of a tool block, include the remaining tool results.
    while end + 1 < len(history):
        current = history[end]
        next_message = history[end + 1]

        current_role = normalize_role(current.get("role"))
        next_role = normalize_role(next_message.get("role"))

        if _is_assistant_tool_call(current) and next_role == "tool":
            end += 1
            continue
        if current_role == "tool" and next_role == "tool":
            end += 1
            continue
        break

    return start, end


@tool(
    agent=[],
    label="Search Past Conversations",
    description=(
        "Search this agent's past conversations with the current user and return "
        "one reconstructed context block with user messages, assistant responses, "
        "and tool usage. Each message line is prefixed with [seq:N | Role] so you "
        "can pass `from_seq=N` to `read_conversation` to drill in further."
    ),
    tags=["memory", "search", "conversations"],
    group="Agent Capabilities",
    icon="magnifying_glass",
)
async def search_past_conversations(query: str) -> str:
    """
    Search conversation history and return one context string for prompt injection.

    Args:
        query: Search text describing prior topics or decisions to recall.

    Returns:
        Reconstructed conversation context string, or the empty-context
        sentinel when nothing matches.
    """
    normalized_query = " ".join(stringify(query).split())
    if not normalized_query:
        raise ToolError(
            "query is required",
            tool_name="search_past_conversations",
            details={"query": query},
        )

    user_id = get_user_id()
    if not user_id:
        raise ToolError(
            "search_past_conversations requires user_id context",
            tool_name="search_past_conversations",
        )

    agent_id = get_agent_id()
    if not agent_id:
        raise ToolError(
            "search_past_conversations requires agent_id context",
            tool_name="search_past_conversations",
        )

    candidates = await ConversationService.search_conversations(
        normalized_query,
        limit=_SEARCH_LIMIT,
        user_id=user_id,
        agent_id=agent_id,
        exclude_source=DAY_AT_A_GLANCE_SOURCE,
    )
    if not candidates:
        return _EMPTY_CONTEXT

    # Import lazily to avoid module import cycles during bootstrap.
    from framework.agents.agent import Agent

    query_lower = normalized_query.lower()
    query_tokens = _tokenize_query(normalized_query)

    context_sections: list[str] = []
    current_size = 0
    for conversation in candidates:
        try:
            history, seq_map = await Agent._rebuild_llm_history_from_parts(
                conversation.id,
                None,
                True,
            )
        except (RuntimeError, ValueError, KeyError) as e:
            logger.warning(
                "search_past_conversations: failed to rebuild conversation history",
                data={"conversation_id": conversation.id, "error": str(e)},
            )
            continue

        if not isinstance(history, list) or not history:
            continue

        anchor_index = _find_anchor_index(history, query_lower, query_tokens)
        start = max(0, anchor_index - _MESSAGE_WINDOW)
        end = min(len(history) - 1, anchor_index + _MESSAGE_WINDOW)
        start, end = _expand_tool_boundaries(history, start, end)
        window = history[start : end + 1]
        window_seqs = seq_map[start : end + 1] if isinstance(seq_map, list) else [None] * len(window)
        if not window:
            continue

        title = stringify(conversation.title or "New Conversation").replace('"', "'")
        created_at = conversation.created_at.isoformat() if conversation.created_at else ""
        updated_at = conversation.updated_at.isoformat() if conversation.updated_at else ""

        lines = [
            (
                f'[Conversation] title="{title}" id="{conversation.id}" '
                f'created_at="{created_at}" updated_at="{updated_at}"'
            )
        ]
        for message, seq in zip(window, window_seqs, strict=False):
            if isinstance(message, dict):
                lines.extend(render_message_lines(message, seq))

        section = "\n".join(line for line in lines if line)
        separator_size = 7 if context_sections else 0  # "\n\n---\n\n"
        remaining = MAX_CONTEXT_CHARS - current_size - separator_size
        if remaining <= 0:
            break
        section = truncate(section, remaining)
        if not section:
            continue

        context_sections.append(section)
        current_size += separator_size + len(section)
        if current_size >= MAX_CONTEXT_CHARS or len(context_sections) >= _MAX_MATCHES:
            break

    if not context_sections:
        return _EMPTY_CONTEXT

    return "\n\n---\n\n".join(context_sections)
