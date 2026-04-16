"""Skill loading capability tool."""

from __future__ import annotations

from framework import tool
from framework.exceptions import ToolError
from framework.skills import global_skill_registry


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
)
async def load_skill(
    skill_name: str,
    file_path: str | None = None,
    action: str = "read",
    query: str | None = None,
) -> str:
    """
    Load skill content by name with filesystem-like access.

    Args:
        skill_name: Skill identifier from the available skills catalog.
        file_path: File path relative to the skill root. If omitted with
            action="read", loads the main SKILL.md body.
        action: One of "read" (default), "list", or "search".
            - read: Load a file's content (SKILL.md body if file_path omitted).
            - list: List all files in the skill directory (or a subdirectory if file_path given).
            - search: Search file contents for a query string. Returns matching filenames + snippets.
        query: Search term for action="search". Required when action is "search".
    """
    try:
        if action == "list":
            return global_skill_registry.list_files(skill_name, directory=file_path)
        if action == "search":
            if not query:
                raise ValueError("query is required when action='search'")
            return global_skill_registry.search_files(skill_name, query=query)
        content = global_skill_registry.load_content(skill_name, file_path=file_path)
    except ValueError as e:
        raise ToolError(
            message=str(e),
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs={"skill_name": skill_name, "file_path": file_path, "action": action},
        ) from e

    return content
