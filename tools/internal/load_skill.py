"""Skill loading capability tool."""

from __future__ import annotations

from framework import tool
from framework.exceptions import ToolError
from framework.skills import global_skill_registry


@tool(
    label="Load Skill",
    tags=["skill", "capability"],
    group="Agent Capabilities",
    icon="book-open",
    description=(
        "Load detailed instructions from an available skill. "
        "Use when a task matches a skill listed in the available skills catalog."
    ),
    source_type="skill",
    show_in_timeline=False,
)
async def load_skill(skill_name: str, file_path: str | None = None) -> str:
    """
    Load skill content by name.

    Args:
        skill_name: Skill identifier from the available skills catalog.
        file_path: Optional file path relative to the skill root. If omitted,
            loads the main SKILL.md body.
    """
    try:
        content = global_skill_registry.load_content(skill_name, file_path=file_path)
    except ValueError as e:
        raise ToolError(
            message=str(e),
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs={"skill_name": skill_name, "file_path": file_path},
        ) from e

    if file_path:
        return content

    skill = global_skill_registry.get_skill(skill_name)
    return f"Base Path: {skill.root}\n\n{content}"

