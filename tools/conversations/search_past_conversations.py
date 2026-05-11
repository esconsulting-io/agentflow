"""
Search past conversations and return one reconstructed context block.
"""

from __future__ import annotations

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


def _anchor_index_for_seq(seq_map: list[int | None], target_seq: int) -> int:
    """Return the history index whose seq matches ``target_seq``.

    Falls back to the closest preceding seq when the FTS-ranked part has
    been filtered out of the rebuilt history (rare — would mean a part is
    visible to FTS but pruned by the history rebuilder). Final fallback is
    the last index so the window still anchors near the conversation end.
    """
    best_index = len(seq_map) - 1
    best_seq = -1
    for index, seq in enumerate(seq_map):
        if seq is None:
            continue
        if seq == target_seq:
            return index
        if seq < target_seq and seq > best_seq:
            best_seq = seq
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

    matches = await ConversationService.search_conversations_for_recall(
        normalized_query,
        user_id=user_id,
        agent_id=agent_id,
        limit=_SEARCH_LIMIT,
        exclude_source=DAY_AT_A_GLANCE_SOURCE,
    )
    if not matches:
        return _EMPTY_CONTEXT

    # Import lazily to avoid module import cycles during bootstrap.
    from framework.agents.agent import Agent

    context_sections: list[str] = []
    current_size = 0
    for match in matches:
        conversation = match.conversation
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

        seq_list = seq_map if isinstance(seq_map, list) else [None] * len(history)
        anchor_index = _anchor_index_for_seq(seq_list, match.anchor_seq)
        start = max(0, anchor_index - _MESSAGE_WINDOW)
        end = min(len(history) - 1, anchor_index + _MESSAGE_WINDOW)
        start, end = _expand_tool_boundaries(history, start, end)
        window = history[start : end + 1]
        window_seqs = seq_list[start : end + 1]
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
