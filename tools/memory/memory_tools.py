from typing import Annotated, Literal

from pydantic import Field

from framework.context.tool_context import get_agent_id, get_user_id
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.memory.memory_service import (
    MAX_MEMORY_CONTENT_CHARS,
    MAX_MEMORY_QUERY_CHARS,
    MEMORY_CONTENT_LIMITS,
    create_memory,
    recall_archival,
)
from framework.memory.sleep_time import suppress_memory_creation
from framework.prompts.system_context import untrusted_context_data

MemoryContent = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_MEMORY_CONTENT_CHARS,
        description=("One durable fact, preference, correction, or useful context item to remember."),
    ),
]
MemoryKind = Annotated[
    Literal["core", "archival"],
    Field(description="core for always-visible durable preferences/identity, archival for searchable specific facts."),
]
MemoryScope = Annotated[
    Literal["user", "agent"],
    Field(description="Store memory for the user across agents, or only for the active agent."),
]
MemoryQuery = Annotated[
    str,
    Field(
        max_length=MAX_MEMORY_QUERY_CHARS, description="Keyword query for archival memory; empty returns all entries."
    ),
]


@tool(
    agent=[],
    name="update_memory",
    label="Remember",
    description=(
        "Save one memory about the current user. Your memory persists across "
        "conversations. Use this sparingly for durable facts, preferences, corrections, "
        "and context the user explicitly wants remembered. Use kind='core' for durable "
        "preferences/identity (always visible to you) or kind='archival' for specific facts like projects and accounts "
        "(searchable on demand). Use scope='user' for facts that are true regardless of "
        "which agent is active (the default — most facts go here). Use scope='agent' for "
        "facts only relevant to the agent you are currently running as (e.g. agent-specific "
        "behavior preferences). Agent scope is per-(user, agent); only this agent will see it."
        " Use explicit memory writes sparingly; prefer them for direct 'remember this' requests "
        "and corrections."
    ),
    tags=["memory", "internal"],
    group="Memory",
    icon="sparkles",
)
async def update_memory(
    content: MemoryContent,
    kind: MemoryKind = "core",
    scope: MemoryScope = "user",
    **kwargs,
) -> str:
    """
    Args:
        content: One memory to save.
        kind: Either 'core' (durable, always visible) or 'archival' (specific, searchable).
        scope: Either 'user' (cross-agent, default) or 'agent' (per-(user, agent), only this agent).
    """
    if kind not in MEMORY_CONTENT_LIMITS:
        return f"Invalid kind '{kind}'. Use 'core' or 'archival'."
    if scope not in {"user", "agent"}:
        return f"Invalid scope '{scope}'. Use 'user' or 'agent'."
    if not isinstance(content, str) or not content.strip():
        return "Memory rejected: content is required."
    if len(content) > MEMORY_CONTENT_LIMITS[kind]:
        return f"Memory rejected: {kind} memory cannot exceed {MEMORY_CONTENT_LIMITS[kind]} characters."
    user_id = get_user_id()
    if not user_id:
        return "Cannot save memory: no active user in context."
    agent_id = get_agent_id() if scope == "agent" else None
    if scope == "agent" and not agent_id:
        return "Cannot save agent-scope memory: no active agent in context."
    try:
        await create_memory(user_id, content, kind, scope=scope, agent_id=agent_id)
    except ValueError as e:
        return f"Memory rejected: {e}. Be more concise."
    conversation_id = kwargs.get("conversation_id")
    if conversation_id:
        suppress_memory_creation(conversation_id)
    return "Memory saved."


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
async def recall_memory(query: MemoryQuery = "") -> str:
    """
    Args:
        query: Keyword search text. Empty string returns all archival memory
            entries in scope-then-recency order.
    """
    if not isinstance(query, str):
        raise ToolError("query must be a string", tool_name="recall_memory")
    if len(query) > MAX_MEMORY_QUERY_CHARS:
        raise ToolError(f"query cannot exceed {MAX_MEMORY_QUERY_CHARS} characters", tool_name="recall_memory")
    user_id = get_user_id()
    if not user_id:
        raise ToolError("recall_memory requires user_id context", tool_name="recall_memory")
    results = await recall_archival(user_id, query, agent_id=get_agent_id())
    if results is None:
        return "No memories stored."
    if not results:
        return "No matching memories found."
    return untrusted_context_data("\n".join(results), source="memory recall")
