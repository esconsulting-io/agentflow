"""Skill loading capability tool."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Annotated, Literal, NoReturn
import uuid

from pydantic import Field

from framework import tool
from framework.context.tool_context import get_artifacts, get_skills, get_tools, is_goal_mode_active
from framework.database.connection import get_database
from framework.database.proposed_assignments import active_proposed_setup
from framework.exceptions import ToolError
from framework.first_party.brand.brand_profile_service import render_runtime_brand_skill, scoped_brand_template
from framework.observability.enhanced_logger import get_logger
from framework.observability.usage_context import get_agent_id
from framework.runtime_resources.artifacts import list_runtime_artifacts
from framework.runtime_resources.skills import list_runtime_skills
from framework.security.redaction import redact_value
from framework.skills import (
    Skill,
    filter_skills_for_runtime,
    get_skill_by_id,
    get_skill_file_content,
    list_skill_file_contents,
    list_skill_file_entries,
)
from framework.skills.skill import (
    filter_skill_file_paths,
    format_skill_body_with_files,
    format_skill_file_list,
    search_skill_files,
)
from framework.skills.validation import MAX_SKILL_FILE_PATH_LENGTH, MAX_SKILL_NAME_LENGTH
from framework.tool_arguments import AppliesWhen

if TYPE_CHECKING:
    from framework.database.postgresql import PostgreSQLSessionPool

logger = get_logger()

TOOL_NAME = "load_skill"
SkillLoadAction = Literal["read", "list", "search"]
MAX_SKILL_SEARCH_QUERY_CHARS = 200
MAX_SKILL_SEARCH_LIMIT = 200
DEFAULT_SKILL_SEARCH_LIMIT = 50
MAX_NAMES_IN_ERROR = 40

# No schema pattern on skill_name: invalid guesses must reach the tool body so
# the not-found error can list the bound catalog. Exact match only — no aliasing.
LoadSkillName = Annotated[str, Field(min_length=1, max_length=MAX_SKILL_NAME_LENGTH)]
LoadSkillFilePath = Annotated[str, Field(min_length=1, max_length=MAX_SKILL_FILE_PATH_LENGTH)]
LoadSkillSearchQuery = Annotated[str, Field(min_length=1, max_length=MAX_SKILL_SEARCH_QUERY_CHARS)]


def _raise_loader_error(error_type: str, message: str, inputs: dict[str, object]) -> NoReturn:
    logger.info(
        "load_skill rejected",
        event=f"{TOOL_NAME}.rejected",
        data={"error_type": error_type, "skill_name": inputs["skill_name"], "action": inputs["action"]},
    )
    raise ToolError(
        message=message,
        tool_name=TOOL_NAME,
        error_type=error_type,
        is_retryable=False,
        inputs=redact_value(inputs, max_depth=2, max_items=10, max_string=256),
    )


def _capped(items: list[str]) -> str:
    shown = ", ".join(items[:MAX_NAMES_IN_ERROR])
    remaining = len(items) - MAX_NAMES_IN_ERROR
    return f"{shown} (+{remaining} more)" if remaining > 0 else shown


def _skill_not_found_message(skill_name: str, available_skills: list[Skill]) -> str:
    names = sorted({skill.name for skill in available_skills})
    catalog = f" Available: {_capped(names)}." if names else " This agent has no skills in its catalog."
    return (
        f"Skill '{skill_name}' not found in this agent's catalog.{catalog} Use an exact <name> from <available_skills>."
    )


def _file_not_found_message(skill_name: str, file_path: str, paths: list[str]) -> str:
    files = _capped(paths) if paths else "(none)"
    return (
        f"File '{file_path}' not found in skill '{skill_name}'. Files: {files}. "
        "Use one of these paths or action='list'; omit file_path to read the skill body."
    )


@dataclass(frozen=True, slots=True)
class _SkillFiles:
    """Reads of one skill's support files, from the tenant database or the rendered brand skill, sorted by path."""

    paths: Callable[[], Awaitable[list[str]]]
    read: Callable[[str], Awaitable[str | None]]
    read_all: Callable[[], Awaitable[list[tuple[str, str]]]]


def _rendered_skill_files(files: Mapping[str, str]) -> _SkillFiles:
    async def paths() -> list[str]:
        return sorted(files)

    async def read(path: str) -> str | None:
        return files.get(path)

    async def read_all() -> list[tuple[str, str]]:
        return sorted(files.items())

    return _SkillFiles(paths=paths, read=read, read_all=read_all)


async def _support_file_paths(db: PostgreSQLSessionPool, skill_id: str) -> list[str]:
    return [entry.path for entry in (await list_skill_file_entries(db, [skill_id]))[skill_id]]


def _validated_search_query(action: SkillLoadAction, query: str | None, inputs: dict[str, object]) -> str | None:
    """Return the search text for ``action='search'`` and ``None`` otherwise, rejecting misplaced queries."""
    if action != "search":
        if query is not None:
            _raise_loader_error("VALIDATION_ERROR", "query is only valid when action='search'.", inputs)
        return None
    if query is None or query != query.strip():
        _raise_loader_error(
            "VALIDATION_ERROR",
            "query is required for action='search' and must not have leading or trailing whitespace.",
            inputs,
        )
    return query


@tool(
    label="Load Skill",
    tags=["skill", "capability"],
    group="Agent Capabilities",
    icon="book",
    description=(
        "Load a skill listed in <available_skills>: its instructions or its support files. Pass "
        "skill_name exactly as the <name> shown there; any other name fails with SKILL_NOT_FOUND listing "
        "valid names. action='read' (default) returns the skill body as markdown, followed by an 'Available "
        "files' list of support-file paths; pass file_path to read one file (SKILL_FILE_NOT_FOUND lists the "
        "valid paths). action='list' returns support-file paths (file_path narrows to a directory). "
        "action='search' (requires query) returns up to limit (default 50) case-insensitive 'path:line: text' "
        "matches from support files (not the body), then '(N more matches; ...)' when more exist. "
        "SKILL_REQUIREMENTS_UNAVAILABLE means the skill needs tools or "
        "artifact types this run lacks: continue without it. Support files are read-only."
    ),
    timeline_source="skill",
    side_effects="none",
    show_in_timeline=False,
    evictable=True,
)
async def load_skill(
    skill_name: LoadSkillName,
    file_path: LoadSkillFilePath | None = None,
    action: SkillLoadAction = "read",
    query: Annotated[LoadSkillSearchQuery | None, AppliesWhen("action", ("search",), required=True)] = None,
    limit: Annotated[int | None, Field(ge=1, le=MAX_SKILL_SEARCH_LIMIT), AppliesWhen("action", ("search",))] = None,
) -> str:
    """Load one skill from the agent's run catalog: its body, one support file, the file list, or a file search.

    Args:
        skill_name: Exact <name> from <available_skills>, e.g. "brand"; no aliases or titles.
        file_path: Support-file path relative to the skill root, as listed under 'Available files', e.g.
            "references/checklist.md". For action="read" omit it to load the skill body; for action="list" it
            narrows to a directory.
        action: "read" (default) a body or file, "list" support-file paths, or "search" support files for query.
        query: Text to find (case-insensitive) in support files.
        limit: Most matches to return, 1-200 (default 50).
    """
    inputs: dict[str, object] = {
        "skill_name": skill_name,
        "file_path": file_path,
        "action": action,
        "query": query,
        "limit": limit,
    }

    if skill_name != skill_name.strip():
        _raise_loader_error("VALIDATION_ERROR", "skill_name must not have leading or trailing whitespace.", inputs)
    if file_path is not None and file_path != file_path.strip():
        _raise_loader_error("VALIDATION_ERROR", "file_path must not have leading or trailing whitespace.", inputs)
    search_query = _validated_search_query(action, query, inputs)

    agent_id = get_agent_id()
    if not agent_id:
        # Missing agent context is a caller bug, not LLM input: refuse loudly
        # instead of falling back to tenant-wide skills.
        _raise_loader_error("MISSING_CONTEXT", "load_skill requires an authenticated agent execution context.", inputs)
    available_tool_names = get_tools()
    if available_tool_names is None:
        _raise_loader_error("MISSING_CONTEXT", "load_skill requires a resolved runtime tool catalog.", inputs)

    db = await get_database()
    # Exact name match against the agent's bound catalog only — no aliases.
    bound_skills = await list_runtime_skills(
        db=db,
        agent_id=agent_id,
        scope=get_skills(),
        goal_mode_active=is_goal_mode_active(),
        tool_names=available_tool_names,
    )
    available_skills = filter_skills_for_runtime(bound_skills, available_tool_names)
    skill = next((s for s in bound_skills if s.name == skill_name), None)
    if skill is None:
        _raise_loader_error("SKILL_NOT_FOUND", _skill_not_found_message(skill_name, available_skills), inputs)

    setup = active_proposed_setup(agent_id)
    unsaved = setup.skills.get(skill.id) if setup is not None else None
    brand_template = (
        None if unsaved is not None else scoped_brand_template(skill.name, is_system_skill=skill.is_system_skill)
    )
    stored = (
        skill
        if unsaved is not None
        else await get_skill_by_id(
            db,
            uuid.UUID(skill.id),
            include_unavailable=False,
            include_body=action == "read" and file_path is None and brand_template is None,
        )
    )
    if stored is None:
        _raise_loader_error("SKILL_NOT_FOUND", _skill_not_found_message(skill_name, available_skills), inputs)
    missing_tools = sorted(stored.required_tools - available_tool_names)
    if missing_tools:
        _raise_loader_error(
            "SKILL_REQUIREMENTS_UNAVAILABLE",
            f"Skill '{skill.name}' needs tools {', '.join(missing_tools)}, which are unavailable in this run; "
            "continue without the skill.",
            inputs,
        )
    if stored.required_artifacts:
        # The same bound-or-composed run catalog that load_artifact_spec reads.
        artifact_types = frozenset(
            artifact.name for artifact in await list_runtime_artifacts(db=db, agent_id=agent_id, scope=get_artifacts())
        )
        missing_artifacts = sorted(stored.required_artifacts - artifact_types)
        if missing_artifacts:
            _raise_loader_error(
                "SKILL_REQUIREMENTS_UNAVAILABLE",
                f"Skill '{skill.name}' needs artifact types {', '.join(missing_artifacts)}, which are unavailable "
                "in this run; continue without the skill.",
                inputs,
            )

    if unsaved is not None:
        files = _rendered_skill_files(unsaved.files)
    elif brand_template is not None:
        brand_body, brand_files = await render_runtime_brand_skill(brand_template)
        stored = replace(stored, body=brand_body)
        files = _rendered_skill_files(brand_files)
    else:
        files = _SkillFiles(
            paths=partial(_support_file_paths, db, skill.id),
            read=partial(get_skill_file_content, db, skill.id),
            read_all=partial(list_skill_file_contents, db, skill.id),
        )
    if action == "list":
        return format_skill_file_list(filter_skill_file_paths(await files.paths(), file_path))
    if search_query is not None:
        return search_skill_files(
            await files.read_all(),
            search_query,
            limit=DEFAULT_SKILL_SEARCH_LIMIT if limit is None else limit,
        )
    if file_path is not None:
        content = await files.read(file_path)
        if content is None:
            paths = await files.paths()
            _raise_loader_error("SKILL_FILE_NOT_FOUND", _file_not_found_message(skill.name, file_path, paths), inputs)
        return content
    return format_skill_body_with_files(stored.require_body(), await files.paths())
