"""Skill loading capability tool."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from framework import tool
from framework.context.tool_context import get_agent_id, get_available_tool_names, get_skills
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.skills import Skill, get_skill, list_skills

SkillLoadAction = Literal["read", "list", "search"]
SKILL_LOAD_ACTIONS: tuple[SkillLoadAction, ...] = ("read", "list", "search")
MAX_SKILL_NAME_CHARS = 128
MAX_SKILL_FILE_PATH_CHARS = 512
MAX_SKILL_SEARCH_QUERY_CHARS = 200
SKILL_NAME_PATTERN = r"^\S+$"

SkillName = Annotated[str, Field(min_length=1, max_length=MAX_SKILL_NAME_CHARS, pattern=SKILL_NAME_PATTERN)]
SkillFilePath = Annotated[str, Field(min_length=1, max_length=MAX_SKILL_FILE_PATH_CHARS)]
SkillSearchQuery = Annotated[str, Field(min_length=1, max_length=MAX_SKILL_SEARCH_QUERY_CHARS)]


def _runtime_capability_notice(skill: Skill, available_tool_names: frozenset[str]) -> str:
    """Describe partial ``requires_any_tools`` availability without rewriting canonical skill content."""
    if not skill.required_any_tools:
        return ""

    available = sorted(skill.required_any_tools & available_tool_names)
    unavailable = sorted(skill.required_any_tools - available_tool_names)
    if not available or not unavailable:
        return ""

    return (
        "<skill_runtime_capabilities>\n"
        f"Available from this skill's optional capability set: {', '.join(available)}\n"
        f"Unavailable in this run: {', '.join(unavailable)}\n"
        "Use only capabilities and skills present in the current catalogs. Names mentioned in this skill are "
        "references, not proof that they are callable or loadable.\n"
        "</skill_runtime_capabilities>\n\n"
    )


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
    skill_name: SkillName,
    file_path: SkillFilePath | None = None,
    action: SkillLoadAction = "read",
    query: SkillSearchQuery | None = None,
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
    inputs = {"skill_name": skill_name, "file_path": file_path, "action": action, "query": query}

    if (
        not isinstance(skill_name, str)
        or not skill_name
        or len(skill_name) > MAX_SKILL_NAME_CHARS
        or any(char.isspace() for char in skill_name)
    ):
        raise ToolError(
            message=(
                "skill_name must be a non-empty name or ID without whitespace "
                f"and no longer than {MAX_SKILL_NAME_CHARS} characters."
            ),
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )
    if file_path is not None and (
        not isinstance(file_path, str)
        or not file_path
        or file_path != file_path.strip()
        or len(file_path) > MAX_SKILL_FILE_PATH_CHARS
    ):
        raise ToolError(
            message=(
                "file_path must be a non-empty relative path without surrounding whitespace "
                f"and no longer than {MAX_SKILL_FILE_PATH_CHARS} characters."
            ),
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )
    if action not in SKILL_LOAD_ACTIONS:
        raise ToolError(
            message=f"action must be one of: {', '.join(SKILL_LOAD_ACTIONS)}.",
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )
    if action == "search":
        if not isinstance(query, str) or not query.strip() or len(query.strip()) > MAX_SKILL_SEARCH_QUERY_CHARS:
            raise ToolError(
                message=(
                    f"query is required for action='search' and cannot exceed {MAX_SKILL_SEARCH_QUERY_CHARS} characters"
                ),
                tool_name="load_skill",
                error_type="SKILL_LOAD_ERROR",
                is_retryable=False,
                inputs=inputs,
            )
        query = query.strip()
    elif query is not None:
        raise ToolError(
            message="query is only valid when action='search'.",
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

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
    # "brand" or "email-drafting".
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

    available_tool_names = get_available_tool_names()
    if available_tool_names is None:
        raise ToolError(
            message="load_skill requires a resolved runtime tool catalog.",
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )
    if "load_skill" not in available_tool_names or not skill.is_available_for_tools(available_tool_names):
        raise ToolError(
            message=f"Skill '{skill_name}' is unavailable because its required tools are not enabled.",
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    try:
        if action == "list":
            return await skill.list_files(db, directory=file_path)
        if action == "search":
            return await skill.search_files(db, query=query)
        if file_path is None:
            hydrated_skill = await get_skill(db, skill.id)
            if hydrated_skill is None:
                raise ValueError(f"Skill '{skill.name}' no longer exists")
            skill = hydrated_skill
            if not skill.is_available_for_tools(available_tool_names):
                raise ValueError(f"Skill '{skill_name}' requirements changed and are not available in this run")
        content = await skill.load_content(db, file_path=file_path)
        return f"{_runtime_capability_notice(skill, available_tool_names)}{content}"
    except ValueError as e:
        raise ToolError(
            message=str(e),
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        ) from e
