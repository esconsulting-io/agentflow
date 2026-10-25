"""Skill loading capability tool."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from framework import tool
from framework.context.tool_context import (
    get_agent_id,
    get_auth_principal,
    get_runtime_artifact_types,
    get_skills,
    get_tools,
)
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.services.brand_profile_service import render_runtime_brand_skill
from framework.skills import Skill, filter_skills_for_runtime, get_skill, list_skills

SkillLoadAction = Literal["read", "list", "search"]
SKILL_LOAD_ACTIONS: tuple[SkillLoadAction, ...] = ("read", "list", "search")
MAX_SKILL_NAME_CHARS = 128
MAX_SKILL_FILE_PATH_CHARS = 512
MAX_SKILL_SEARCH_QUERY_CHARS = 200
MAX_AVAILABLE_SKILLS_IN_ERROR = 40

# No schema pattern on skill_name: invalid guesses must reach the tool body so
# the not-found error can list the bound catalog. Exact match only — no aliasing.
SkillName = Annotated[str, Field(min_length=1, max_length=MAX_SKILL_NAME_CHARS)]
SkillFilePath = Annotated[str, Field(min_length=1, max_length=MAX_SKILL_FILE_PATH_CHARS)]
SkillSearchQuery = Annotated[str, Field(min_length=1, max_length=MAX_SKILL_SEARCH_QUERY_CHARS)]


def _format_available_skills(skills: list[Skill]) -> str:
    names = sorted({skill.name for skill in skills})
    if not names:
        return " This agent has no skills in its catalog."
    shown = names[:MAX_AVAILABLE_SKILLS_IN_ERROR]
    suffix = f" Available skills: {', '.join(shown)}"
    remaining = len(names) - len(shown)
    if remaining > 0:
        suffix += f" (+{remaining} more)"
    return suffix + "."


async def _load_runtime_brand_content(
    *,
    action: SkillLoadAction,
    file_path: str | None,
    query: str | None,
) -> str:
    body, files = await render_runtime_brand_skill()
    paths = sorted(path for path in files if path != "SKILL.md")
    if action == "list":
        if file_path is not None:
            prefix = f"{file_path.rstrip('/')}/"
            paths = [path for path in paths if path.startswith(prefix)]
        return "\n".join(paths) if paths else "(no files)"
    if action == "search":
        assert query is not None
        query_lower = query.lower()
        results: list[str] = []
        for path in paths:
            for line_number, line in enumerate(files[path].splitlines(), 1):
                if query_lower in line.lower():
                    results.append(f"{path}:{line_number}: {line.strip()}")
        return "\n".join(results[:20]) if results else f"No matches for '{query}'"
    if file_path is not None:
        if file_path not in files:
            raise ValueError(f"File '{file_path}' not found for skill 'brand'")
        return files[file_path]
    if paths:
        listing = "\n".join(f"  {path}" for path in paths)
        return f"{body}\n\n---\nAvailable files (use load_skill with file_path to read):\n{listing}"
    return body


@tool(
    label="Load Skill",
    tags=["skill", "capability"],
    group="Agent Capabilities",
    icon="book",
    description=(
        "Load content or support files for a skill in the current catalog. "
        "Pass skill_name as the exact <name> from <available_skills>."
    ),
    timeline_source="skill",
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
    Load skill content by catalog name with filesystem-like access.

    Args:
        skill_name: Exact <name> from the current <available_skills> catalog.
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
        or skill_name != skill_name.strip()
        or len(skill_name) > MAX_SKILL_NAME_CHARS
    ):
        raise ToolError(
            message=(
                "skill_name must be a non-empty name without leading/trailing whitespace "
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
        if (
            not isinstance(query, str)
            or not query
            or query != query.strip()
            or len(query) > MAX_SKILL_SEARCH_QUERY_CHARS
        ):
            raise ToolError(
                message=(
                    "query is required for action='search', must have no leading/trailing whitespace, "
                    f"and cannot exceed {MAX_SKILL_SEARCH_QUERY_CHARS} characters"
                ),
                tool_name="load_skill",
                error_type="SKILL_LOAD_ERROR",
                is_retryable=False,
                inputs=inputs,
            )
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
    # Exact name match against the agent's bound catalog only — no aliases.
    bound_skills = await list_skills(db=db, agent_id=agent_id, scope=get_skills())
    principal = get_auth_principal()
    bound_skills = [
        skill
        for skill in bound_skills
        if runtime_resource_is_enabled(
            principal,
            resource_type="skill",
            resource_name=skill.name,
            resource_id=str(skill.id),
        )
    ]
    available_tool_names = get_tools()
    if available_tool_names is None:
        raise ToolError(
            message="load_skill requires a resolved runtime tool catalog.",
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )
    available_artifact_types = get_runtime_artifact_types()
    if available_artifact_types is None:
        raise ToolError(
            message="load_skill requires a resolved runtime artifact catalog.",
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )
    available_skills = filter_skills_for_runtime(bound_skills, available_tool_names, available_artifact_types)
    skill = next((s for s in bound_skills if s.name == skill_name), None)
    if skill is None:
        raise ToolError(
            message=(
                f"Skill '{skill_name}' not found in this agent's catalog."
                f"{_format_available_skills(available_skills)} "
                "Use an exact <name> from <available_skills>."
            ),
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    if "load_skill" not in available_tool_names or not skill.required_tools <= available_tool_names:
        raise ToolError(
            message=f"Skill '{skill_name}' is unavailable because its required tools are not enabled.",
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )
    if not skill.required_artifacts <= available_artifact_types:
        raise ToolError(
            message=(
                f"Skill '{skill_name}' is unavailable because the artifacts it teaches are not assigned to this "
                f"agent for this run.{_format_available_skills(available_skills)}"
            ),
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    try:
        if skill.name == "brand":
            return await _load_runtime_brand_content(
                action=action,
                file_path=file_path,
                query=query,
            )
        if action == "list":
            return await skill.list_files(db, directory=file_path)
        if action == "search":
            return await skill.search_files(db, query=query)
        if file_path is None:
            hydrated_skill = await get_skill(db, skill.id)
            if hydrated_skill is None:
                raise ValueError(f"Skill '{skill.name}' no longer exists")
            skill = hydrated_skill
            if not skill.is_available_for_runtime(available_tool_names, available_artifact_types):
                raise ValueError(f"Skill '{skill_name}' requirements changed and are not available in this run")
        return await skill.load_content(db, file_path=file_path)
    except ValueError as e:
        raise ToolError(
            message=str(e),
            tool_name="load_skill",
            error_type="SKILL_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        ) from e
