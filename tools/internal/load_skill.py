"""Skill loading capability tool."""

from __future__ import annotations

from framework import tool
from framework.context.tool_context import get_agent_id, get_skills
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.skills import list_skills


@tool(
    label="Load Skill",
    tags=["skill", "capability"],
    group="Agent Capabilities",
    icon="book",
    description=(
        "Load skill content, list files, or search within a skill directory. "
        "Use when a task matches a skill listed in the available skills catalog."
    ),
    source_type="skill",
    show_in_timeline=False,
    evictable=True,
)
async def load_skill(
    skill_name: str,
    file_path: str | None = None,
    action: str = "read",
    query: str | None = None,
) -> str:
    """
    Load skill content by name or id with filesystem-like access.

    Args:
        skill_name: Skill id (UUID) or name from the available skills catalog.
        file_path: File path relative to the skill root. If omitted with
            action="read", loads the main body.
        action: One of "read" (default), "list", or "search".
            - read: Load a file's content (body if file_path omitted).
            - list: List all files in the skill (or a subdirectory if file_path given).
            - search: Search file contents for a query string.
        query: Search term for action="search". Required when action is "search".
    """
    inputs = {"skill_name": skill_name, "file_path": file_path, "action": action}

    agent_id = get_agent_id()
    if not agent_id:
        # Tools always run inside an agent's turn loop, which binds
        # ``current_agent_id`` before invoking us. Missing context = caller
        # bug, not LLM input — refuse loudly instead of leaking tenant-wide
        # skills via the bypass below.
        raise ToolError(
            message="load_skill requires an agent execution context.",
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    db = await get_database()
    # Intersect by name OR id against the agent's bound catalog so the LLM
    # can't probe other agents' skills by guessing kebab-case names like
    # "brand" or "email-composition".
    skill = next(
        (
            s
            for s in await list_skills(db=db, agent_id=agent_id, scope=get_skills())
            if s.name == skill_name or s.id == skill_name
        ),
        None,
    )
    if skill is None:
        raise ToolError(
            message=f"Skill '{skill_name}' not found in this agent's catalog.",
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    try:
        if action == "list":
            return await skill.list_files(db, directory=file_path)
        if action == "search":
            if not query:
                raise ValueError("query is required when action='search'")
            return await skill.search_files(db, query=query)
        return await skill.load_content(db, file_path=file_path)
    except ValueError as e:
        raise ToolError(
            message=str(e),
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        ) from e
