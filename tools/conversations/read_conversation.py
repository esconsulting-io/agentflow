"""
Paginated drill-in tool for past conversations.

Companion to auto-recall and ``search_past_conversations``. Recall returns a ±5
window around the best-matching anchor; this tool reads arbitrary slices of a
specific conversation by id when the windowed result isn't enough.

Both tools share the per-agent scoping invariant: a conversation is only
visible to the agent that ran it (matched on ``conversation.agent_id``) and to
users with a sufficient conversation grant. Either mismatch returns the same
opaque "Conversation not found" error so existence isn't leaked across agents
or users.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from framework.context.tool_context import get_agent_id, get_user_id
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService
from tools.conversations._render import (
    MAX_CONTEXT_CHARS,
    render_part_line,
    truncate,
)

_MIN_LIMIT = 1
_MAX_LIMIT = 200
_DEFAULT_LIMIT = 50
_MAX_CONVERSATION_ID_CHARS = 256
_NOT_FOUND = "Conversation not found"

ConversationId = Annotated[str, Field(min_length=1, max_length=_MAX_CONVERSATION_ID_CHARS)]
ConversationFromSeq = Annotated[int, Field(ge=0)]
ConversationLimit = Annotated[int, Field(ge=_MIN_LIMIT, le=_MAX_LIMIT)]


@tool(
    name="read_conversation",
    label="Read Past Conversation",
    description=(
        "Read messages from a past conversation that THIS agent had with the user. "
        "Use a conversation id from auto-recall or `search_past_conversations` when the excerpt doesn't have "
        "enough context. The result is terminated by either `[next_seq: N]` (more "
        "available — pass that exact N back as `from_seq` to continue) or "
        "`[end_of_conversation]`. Returns ToolError if the conversation was not run "
        "by this agent or is not visible to this user."
    ),
    tags=["memory", "conversations"],
    group="Agent Capabilities",
    icon="chat_bubble_left_right",
    evictable=True,
)
async def read_conversation(
    target_conversation_id: ConversationId,
    from_seq: ConversationFromSeq | None = None,
    limit: ConversationLimit = _DEFAULT_LIMIT,
) -> str:
    """
    Read a paginated slice of messages from a past conversation.

    Args:
        target_conversation_id: The conversation id from auto-recall or `search_past_conversations`.
        from_seq: Lowest `seq` to include (inclusive). ``None`` or ``0`` starts
            from the very first part. Must be non-negative. When paginating,
            pass the exact integer from a prior call's `[next_seq: N]` marker.
        limit: Max parts to render. Must be between 1 and 200. Default 50.

    Returns:
        Rendered messages in `[seq:N | Role] ...` format, terminated by either
        `[next_seq: N]` (more available — pass N as the next call's `from_seq`)
        or `[end_of_conversation]`.
    """
    if not isinstance(target_conversation_id, str) or not target_conversation_id:
        raise ToolError(
            "target_conversation_id is required",
            tool_name="read_conversation",
        )
    if not target_conversation_id.strip():
        raise ToolError(
            "target_conversation_id is required",
            tool_name="read_conversation",
        )
    if target_conversation_id != target_conversation_id.strip():
        raise ToolError(
            "target_conversation_id cannot contain surrounding whitespace",
            tool_name="read_conversation",
            details={"target_conversation_id": target_conversation_id},
        )
    if len(target_conversation_id) > _MAX_CONVERSATION_ID_CHARS:
        raise ToolError(
            f"target_conversation_id cannot exceed {_MAX_CONVERSATION_ID_CHARS} characters",
            tool_name="read_conversation",
            details={"target_conversation_id_length": len(target_conversation_id)},
        )

    if from_seq is not None and (isinstance(from_seq, bool) or not isinstance(from_seq, int) or from_seq < 0):
        raise ToolError(
            "from_seq must be a non-negative integer",
            tool_name="read_conversation",
            details={"from_seq": from_seq},
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < _MIN_LIMIT or limit > _MAX_LIMIT:
        raise ToolError(
            f"limit must be an integer between {_MIN_LIMIT} and {_MAX_LIMIT}",
            tool_name="read_conversation",
            details={"limit": limit},
        )

    user_id = get_user_id()
    if not user_id:
        raise ToolError(
            "read_conversation requires user_id context",
            tool_name="read_conversation",
        )

    agent_id = get_agent_id()
    if not agent_id:
        raise ToolError(
            "read_conversation requires agent_id context",
            tool_name="read_conversation",
        )

    bounded_limit = limit
    # ``min_seq`` on the DB layer is strict-greater (seq > min_seq). To make
    # ``from_seq`` inclusive (seq >= from_seq), we subtract one. ``from_seq=0``
    # is a no-op (seq column is non-negative) so we leave min_seq=None.
    min_seq = (from_seq - 1) if isinstance(from_seq, int) and from_seq > 0 else None

    conversation = await ConversationService.get_conversation(target_conversation_id)
    if conversation is None or conversation.agent_id != agent_id:
        raise ToolError(_NOT_FOUND, tool_name="read_conversation")
    if not await verify_conversation_access(target_conversation_id, user_id, required_access_level="viewer"):
        raise ToolError(_NOT_FOUND, tool_name="read_conversation")

    # Fetch one extra row to detect "more available" without a second query.
    parts = await ConversationService.get_conversation_parts(
        target_conversation_id,
        parent_call_id="__unset__",
        limit=bounded_limit + 1,
        min_seq=min_seq,
    )

    more_available = len(parts) > bounded_limit
    visible_parts = parts[:bounded_limit]

    rendered_lines: list[str] = []
    used_chars = 0
    # Highest seq we successfully consumed — whether rendered or deliberately
    # skipped (system_event etc.). Drives the [next_seq] cursor so a chunk of
    # unrenderable parts still advances pagination instead of looping.
    last_consumed_seq: int | None = None
    # Set to the seq of a part we COULD NOT consume because the char cap was
    # hit. That part needs to be re-fetched, so the cursor points at it (not
    # past it).
    truncated_at_seq: int | None = None
    # True when the char cap fired AFTER consuming a part — visible_parts may
    # still hold unrendered rows even when ``more_available`` is False (no DB
    # sentinel), so the marker must point past the consumed part.
    hit_char_cap_after_consume = False
    for part in visible_parts:
        part_seq = part.seq if isinstance(part.seq, int) else None
        lines = render_part_line(part)
        if not lines:
            # Non-renderable (system_event etc.) — counts as consumed.
            if part_seq is not None:
                last_consumed_seq = part_seq
            continue
        block = "\n".join(lines)
        separator_size = 1 if rendered_lines else 0  # newline between blocks
        remaining = MAX_CONTEXT_CHARS - used_chars - separator_size
        if remaining <= 0:
            truncated_at_seq = part_seq
            break
        block = truncate(block, remaining)
        if not block:
            truncated_at_seq = part_seq
            break
        rendered_lines.append(block)
        used_chars += separator_size + len(block)
        if part_seq is not None:
            last_consumed_seq = part_seq
        if used_chars >= MAX_CONTEXT_CHARS:
            hit_char_cap_after_consume = True
            break

    body = "\n".join(rendered_lines)

    if truncated_at_seq is not None:
        # Re-fetch the part we couldn't fit, not the one after it.
        marker = f"[next_seq: {truncated_at_seq}]"
    elif (more_available or hit_char_cap_after_consume) and last_consumed_seq is not None:
        # Either the DB has rows beyond our slice, or the char cap fired
        # mid-slice with visible parts still unread — both demand pagination.
        marker = f"[next_seq: {last_consumed_seq + 1}]"
    else:
        marker = "[end_of_conversation]"

    return f"{body}\n{marker}" if body else marker
