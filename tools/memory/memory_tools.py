from datetime import datetime
import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError

from framework import ToolRuntimeContext
from framework.context.tool_context import get_agent_id, get_conversation_id, get_user_id
from framework.database.base import MemoryContentConflict
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.memory.memory_service import (
    MAX_MEMORY_CONTENT_CHARS,
    MAX_MEMORY_QUERY_CHARS,
    MemoryOperation,
    create_memory,
    delete_memory,
    list_core_memories,
    recall_archival_matches,
    update_memory,
)
from framework.memory.sleep_time import suppress_memory_creation
from framework.services.settings_service import SettingsService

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
    Field(
        description=(
            "core for durable preferences/identity eligible for automatic context within the memory budget, "
            "archival for searchable specific facts."
        )
    ),
]
MemoryScope = Annotated[
    Literal["user", "agent"],
    Field(description="Store memory for the user across agents, or only for the active agent."),
]
MemoryQuery = Annotated[
    str,
    Field(
        max_length=MAX_MEMORY_QUERY_CHARS,
        description=(
            "Focused query for archival memory (semantic + keyword); core memory is also returned, "
            "and an empty query returns the default view-all result."
        ),
    ),
]
MemoryId = Annotated[
    str,
    Field(description="Stable memory row ID returned by save_memory or recall_memory."),
]


def _recall_match_item(index: int, match: object) -> dict[str, object]:
    missing = object()
    memory_id = getattr(match, "id", missing)
    content = getattr(match, "content", missing)
    kind = getattr(match, "kind", missing)
    scope = getattr(match, "scope", missing)
    agent_id = getattr(match, "agent_id", missing)
    if any(value is missing for value in (memory_id, content, kind, scope, agent_id)):
        raise ValueError("missing memory match attribute")
    if memory_id is None or content is None or kind is None or scope is None:
        raise ValueError("memory match has empty required attribute")
    if not isinstance(content, str):
        raise ValueError("memory match has non-string content")
    if kind not in {"core", "archival"}:
        raise ValueError("memory match has invalid kind")
    if scope not in {"user", "agent"}:
        raise ValueError("memory match has invalid scope")
    # User-scope rows deliberately carry no agent_id; agent-scope rows require
    # the non-empty id validated by the memory service.
    if scope == "agent" and (not isinstance(agent_id, str) or not agent_id):
        raise ValueError("agent-scope memory match requires agent_id")
    if scope == "user" and agent_id is not None:
        raise ValueError("user-scope memory match must not include agent_id")
    updated_at = getattr(match, "updated_at", None)
    if not isinstance(updated_at, datetime):
        raise ValueError("memory match requires its exact saved version")
    item: dict[str, object] = {
        "number": index,
        "id": memory_id,
        "content": content,
        "kind": kind,
        "scope": scope,
        "updated_at": updated_at.isoformat(),
    }
    if scope == "agent":
        item["agent_id"] = agent_id
    return item


def _validate_memory_id(raw_memory_id: object, *, tool_name: str, source: str) -> str:
    if raw_memory_id is None or raw_memory_id == "":
        raise ToolError(f"{source} an empty memory id", tool_name=tool_name)
    memory_id = str(raw_memory_id)
    try:
        parsed_memory_id = UUID(memory_id)
    except ValueError as e:
        raise ToolError(f"{source} a malformed memory id", tool_name=tool_name) from e
    if str(parsed_memory_id) != memory_id:
        raise ToolError(f"{source} a malformed memory id", tool_name=tool_name)
    return memory_id


async def _require_memory_enabled(user_id: str, *, tool_name: str) -> None:
    settings = await SettingsService().get_settings(user_id)
    if not settings["capabilities"]["memoryEnabled"]:
        raise ToolError("Memory is turned off in settings.", tool_name=tool_name)


@tool(
    name="save_memory",
    label="Remember",
    description=(
        "Save one memory about the current user. Your memory persists across "
        "conversations. Use this sparingly for durable facts, preferences, corrections, "
        "and context the user explicitly wants remembered. Use kind='core' for durable "
        "preferences/identity eligible for automatic context within the memory budget or "
        "kind='archival' for specific facts like projects and accounts "
        "(searchable on demand). Use scope='user' for facts that are true regardless of "
        "which agent is active (the default — most facts go here). Use scope='agent' for "
        "facts only relevant to the agent you are currently running as (e.g. agent-specific "
        "behavior preferences). Agent scope is per-(user, agent); only this agent will see it."
        " Use explicit memory writes sparingly; prefer them for direct 'remember this' requests "
        "and corrections. To correct a recalled memory in place, pass memory_id and its exact updated_at as "
        "expected_updated_at; omit kind/scope to preserve its identity, provenance and expiry. "
        "If the version changed, recall it again before reconsidering the correction."
    ),
    tags=["memory", "internal"],
    group="Memory",
    icon="sparkles",
)
async def save_memory(
    content: MemoryContent,
    kind: MemoryKind | None = None,
    scope: MemoryScope | None = None,
    memory_id: MemoryId | None = None,
    expected_updated_at: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?$")]
    | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> str:
    """Save one durable memory for the current user.

    Args:
        content: One memory to save.
        kind: Either 'core' (durable, eligible for automatic context within the memory budget) or
            'archival' (specific, searchable).
        scope: Create only: user (default) or agent. Omit on correction.
        memory_id: Correct this exact recalled memory instead of creating another one.
        expected_updated_at: Exact recalled version, required with memory_id.
    """
    user_id = get_user_id()
    if not user_id:
        raise ToolError("save_memory requires user_id context", tool_name="save_memory")
    if memory_id is None and expected_updated_at is not None:
        raise ToolError("expected_updated_at requires memory_id.", tool_name="save_memory")
    if memory_id is not None and (expected_updated_at is None or kind is not None or scope is not None):
        raise ToolError("Corrections require expected_updated_at; omit kind and scope.", tool_name="save_memory")
    await _require_memory_enabled(user_id, tool_name="save_memory")
    try:
        if memory_id is not None:
            checked_id = _validate_memory_id(memory_id, tool_name="save_memory", source="save_memory received")
            assert expected_updated_at is not None
            memory = await update_memory(
                user_id,
                checked_id,
                content=content,
                expected_updated_at=datetime.fromisoformat(expected_updated_at),
                requesting_agent_id=get_agent_id(),
                enforce_agent_scope=True,
            )
            if memory is None:
                raise ToolError("Memory not found in this user's active agent scope.", tool_name="save_memory")
        else:
            operation = MemoryOperation(
                action="add",
                content=content,
                kind=kind if kind is not None else "core",
                scope=scope if scope is not None else "user",
                agent_id=get_agent_id() if scope == "agent" else None,
            )
            assert operation.content is not None and operation.kind is not None
            memory = await create_memory(
                user_id,
                operation.content,
                operation.kind,
                scope=operation.scope,
                agent_id=operation.agent_id,
                source_conversation_id=runtime.conversation.conversation_id,
            )
    except MemoryContentConflict as e:
        raise ToolError(str(e), tool_name="save_memory", error_type="MemoryContentChanged") from e
    except ValueError as e:
        raise ToolError(f"Memory rejected: {e}.", tool_name="save_memory") from e
    except SQLAlchemyError as e:
        raise ToolError("Memory operation failed.", tool_name="save_memory") from e
    conversation_id = runtime.conversation.conversation_id
    if conversation_id:
        suppress_memory_creation(conversation_id)
    raw_memory_id = None if memory.id is None else str(memory.id)
    memory_id = _validate_memory_id(raw_memory_id, tool_name="save_memory", source="save_memory returned")
    return f"Memory saved. id={memory_id}"


@tool(
    name="forget_memory",
    label="Forget Memory",
    description=(
        "Delete one stored memory by its stable memory ID. Use recall_memory first when you need to find the "
        "specific memory to forget. This removes the row from future recall and core-memory context."
    ),
    tags=["memory", "internal"],
    group="Memory",
    icon="sparkles",
)
async def forget_memory(memory_id: MemoryId) -> str:
    """Delete one memory by id.

    Args:
        memory_id: Stable memory row ID returned by save_memory or recall_memory.
    """
    user_id = get_user_id()
    if not user_id:
        raise ToolError("forget_memory requires user_id context", tool_name="forget_memory")
    validated_memory_id = _validate_memory_id(memory_id, tool_name="forget_memory", source="forget_memory received")
    try:
        deleted = await delete_memory(
            user_id,
            validated_memory_id,
            requesting_agent_id=get_agent_id(),
            enforce_agent_scope=True,
        )
    except SQLAlchemyError as e:
        raise ToolError(f"Memory operation failed: {e}", tool_name="forget_memory") from e
    if not deleted:
        raise ToolError(f"Memory not found: {validated_memory_id}", tool_name="forget_memory")
    conversation_id = get_conversation_id()
    if conversation_id:
        suppress_memory_creation(conversation_id)
    return "Memory forgotten."


@tool(
    name="recall_memory",
    label="Recall Memory",
    description=(
        "Search stored memory for facts about the current user. "
        "Matching is hybrid (semantic embeddings + keyword full-text search), so "
        "either concrete terms (account names, project codenames, deadlines, "
        "decisions) or a natural-language description of what you are looking for "
        "works for archival memory. Core memory is also returned so you can "
        "retrieve durable facts omitted from the automatic context. Pass an empty "
        "query to retrieve the default view-all result."
    ),
    tags=["memory", "internal"],
    group="Memory",
    icon="sparkles",
)
async def recall_memory(query: MemoryQuery = "") -> str:
    """Recall the current user's memories matching a query.

    Args:
        query: Search text for archival memory (semantic + keyword). Core memory is also
            returned; an empty string returns the default view-all result.
    """
    user_id = get_user_id()
    if not user_id:
        raise ToolError("recall_memory requires user_id context", tool_name="recall_memory")
    await _require_memory_enabled(user_id, tool_name="recall_memory")
    agent_id = get_agent_id()
    matches = await recall_archival_matches(user_id, query, agent_id=agent_id)
    core_memories = await list_core_memories(user_id)
    if agent_id:
        core_memories.extend(await list_core_memories(user_id, scope="agent", agent_id=agent_id))
    if matches is None and not core_memories:
        return "No memories stored."
    if not matches and not core_memories:
        return "No matching memories found."
    # Preserve archival service-owned ranking; core expansion is appended in its
    # database order because it is a bounded recovery path, not a search result.
    try:
        items = [
            _recall_match_item(index, match) for index, match in enumerate([*(matches or []), *core_memories], start=1)
        ]
        serialized_items = json.dumps(items, indent=2)
    except ValueError as exc:
        raise ToolError("recall_memory received a malformed memory match", tool_name="recall_memory") from exc
    return serialized_items
