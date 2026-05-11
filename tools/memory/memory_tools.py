from typing import Literal

from framework.context.tool_context import get_agent_id, get_user_id
from framework.decorators.tool import tool
from framework.memory.memory_service import (
    BLOCK_SIZE_LIMITS,
    MemoryBlockConflict,
    recall_archival,
    update_memory_block_with_cas,
)
from framework.memory.sleep_time import suppress_memory_creation


@tool(
    agent=[],
    name="update_memory",
    label="Remember",
    description=(
        "Update your memory about the current user. Your memory persists across "
        "conversations. Use this sparingly for durable facts, preferences, corrections, "
        "and context the user explicitly wants remembered. Pass the COMPLETE updated "
        "memory content (not just the changes). Recall archival memory before replacing "
        "it so you do not accidentally drop existing facts. Use block_type 'core' for "
        "durable preferences/identity (always "
        "visible to you) or 'archival' for specific facts like projects and accounts "
        "(searchable on demand). Use scope='user' for facts that are true regardless of "
        "which agent is active (the default — most facts go here). Use scope='agent' for "
        "facts only relevant to the agent you are currently running as (e.g. agent-specific "
        "behavior preferences). Agent scope is per-(user, agent); only this agent will see it."
        " Use explicit memory writes sparingly; prefer them for direct 'remember this' requests "
        "and corrections. Before updating archival memory, recall the current archival block first "
        "because this tool replaces the complete block."
    ),
    tags=["memory", "internal"],
    group="Memory",
    icon="sparkles",
)
async def update_memory(
    content: str,
    block_type: Literal["core", "archival"] = "core",
    scope: Literal["user", "agent"] = "user",
    **kwargs,
) -> str:
    """
    Args:
        content: The complete, updated memory block content.
        block_type: Either 'core' (durable, always visible) or 'archival' (specific, searchable).
        scope: Either 'user' (cross-agent, default) or 'agent' (per-(user, agent), only this agent).
    """
    if block_type not in BLOCK_SIZE_LIMITS:
        return f"Invalid block_type '{block_type}'. Use 'core' or 'archival'."
    if scope not in {"user", "agent"}:
        return f"Invalid scope '{scope}'. Use 'user' or 'agent'."
    user_id = get_user_id()
    agent_id = get_agent_id() if scope == "agent" else None
    if scope == "agent" and not agent_id:
        return "Cannot save agent-scope memory: no active agent in context."
    try:
        await update_memory_block_with_cas(user_id, content, block_type, scope=scope, agent_id=agent_id)
    except ValueError as e:
        return f"Memory rejected: {e}. Be more concise."
    except MemoryBlockConflict:
        # Another writer (another tab, the sleep-time path, a parallel
        # agent turn) updated the same block between our read and write.
        # The write was NOT applied. No retry guidance — the agent will
        # see the current state on the next turn (core memory refreshes
        # into the system prompt; archival via recall_memory).
        return "Memory update conflicted with a concurrent write and was not applied."
    conversation_id = kwargs.get("conversation_id")
    if conversation_id:
        suppress_memory_creation(conversation_id)
    return "Memory updated."


@tool(
    agent=[],
    name="recall_memory",
    label="Recall Memory",
    description=(
        "Search your archival memory for stored facts about the current user. "
        "Matching is keyword-based via Postgres full-text search, so use the "
        "concrete terms you expect to appear in the note (account names, "
        "project codenames, deadlines, decisions) rather than full sentences. "
        "Pass an empty query to retrieve all stored entries in scope-then-recency order."
    ),
    tags=["memory", "internal"],
    group="Memory",
    icon="sparkles",
)
async def recall_memory(query: str = "") -> str:
    """
    Args:
        query: Keyword search text. Empty string returns all archival memory
            entries in scope-then-recency order.
    """
    results = await recall_archival(get_user_id(), query, agent_id=get_agent_id())
    if results is None:
        return "No memories stored."
    if not results:
        return "No matching memories found."
    return "\n".join(results)
