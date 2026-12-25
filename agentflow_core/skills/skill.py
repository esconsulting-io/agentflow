"""
Skill registry — DB-backed.

A skill is a row in the ``skills`` table plus zero or more support files in
``skill_files``. The body is the SKILL.md content; support files are loaded
on demand by the agent via the ``load_skill`` tool.

Progressive disclosure for the LLM:
- Level 1 (system prompt): name + description, injected via ``available_skills``.
- Level 2 (on activation): full body, returned by the ``load_skill`` tool.
- Level 3 (on demand): support files, returned by ``load_skill`` with file_path.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
import uuid

from pydantic import JsonValue
from sqlalchemy import RowMapping, text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.catalog_ownership import catalog_owners
from agentflow_core.catalog_scope_policy import can_read_catalog_owner, catalog_owner_reader
from agentflow_core.database.proposed_assignments import assignment_text
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


@dataclass(frozen=True, slots=True)
class SkillFileEntry:
    """One support file of a skill: its relative path and content size in bytes."""

    path: str
    size: int


def search_skill_files(files: Iterable[tuple[str, str]], query: str, *, limit: int) -> str:
    """Return the first ``limit`` case-insensitive ``path:line: text`` matches in file and line order.

    When more matches exist, a final line states how many were left out.
    """
    query_lower = query.lower()
    results = [
        f"{path}:{line_number}: {line.strip()}"
        for path, content in files
        for line_number, line in enumerate(content.splitlines(), 1)
        if query_lower in line.lower()
    ]
    if not results:
        return f"No matches for '{query}'"
    remaining = len(results) - limit
    if remaining <= 0:
        return "\n".join(results)
    return "\n".join([*results[:limit], f"({remaining} more matches; narrow the query or read the file)"])


def filter_skill_file_paths(paths: Iterable[str], directory: str | None) -> list[str]:
    """Keep the paths under ``directory`` (every path when it is ``None``), preserving order."""
    if directory is None:
        return list(paths)
    prefix = f"{directory.rstrip('/')}/"
    return [path for path in paths if path.startswith(prefix)]


def format_skill_file_list(paths: Sequence[str]) -> str:
    """Render support-file paths one per line, or ``(no files)``."""
    return "\n".join(paths) if paths else "(no files)"


def format_skill_body_with_files(body: str, paths: Sequence[str]) -> str:
    """Append the support-file listing that tells the model how to read each file."""
    if not paths:
        return body
    listing = "\n".join(f"  {path}" for path in paths)
    return f"{body}\n\n---\nAvailable files (use load_skill with file_path to read):\n{listing}"


@dataclass(frozen=True, slots=True)
class Skill:
    """Skill catalog entry.

    ``body`` and ``frontmatter`` are ``None`` when the query that produced the
    entry did not load them (catalog listings); code that needs them calls
    ``require_body`` / ``require_frontmatter``.
    """

    id: str
    name: str
    description: str
    body: str | None
    tags: tuple[str, ...]
    required_tools: frozenset[str]
    required_artifacts: frozenset[str]
    required_skills: frozenset[str]
    available: bool
    created_by_user_id: str | None
    is_system_skill: bool
    created_at: datetime | None
    updated_at: datetime | None
    revision: int
    frontmatter: dict[str, JsonValue] | None
    owner_scope: ScopeRef | None

    def is_available_for_runtime(self, available_tool_names: frozenset[str]) -> bool:
        """Return whether this skill's required tools are callable this run.

        Artifact and skill availability is not checked here: the resource
        dependency graph includes a skill's ``required_artifacts`` and
        ``required_skills`` with it and omits the skill when one of them is
        unavailable.
        """
        return self.required_tools <= available_tool_names

    def require_body(self) -> str:
        if self.body is None:
            raise RuntimeError(f"Skill '{self.name}' was loaded without its body")
        return self.body

    def require_frontmatter(self) -> dict[str, JsonValue]:
        if self.frontmatter is None:
            raise RuntimeError(f"Skill '{self.name}' was loaded without its frontmatter")
        return self.frontmatter


async def get_skill_file_content(
    db: PostgreSQLSessionPool, skill_id: str, path: str, *, session: AsyncSession | None = None
) -> str | None:
    """Return one support file's content, or ``None`` when the skill has no file at ``path``."""
    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(
            sa_text("SELECT content FROM skill_files WHERE skill_id = :skill_id AND path = :path"),
            {"skill_id": uuid.UUID(skill_id), "path": path},
        )
        return result.scalar_one_or_none()


async def list_skill_file_contents(
    db: PostgreSQLSessionPool, skill_id: str, *, session: AsyncSession | None = None
) -> list[tuple[str, str]]:
    """Return every support file of a skill as ``(path, content)``, sorted by path."""
    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(
            sa_text("SELECT path, content FROM skill_files WHERE skill_id = :skill_id ORDER BY path"),
            {"skill_id": uuid.UUID(skill_id)},
        )
        return [(path, content) for path, content in result.all()]


async def list_skill_file_entries(
    db: PostgreSQLSessionPool, skill_ids: Sequence[str], *, session: AsyncSession | None = None
) -> dict[str, list[SkillFileEntry]]:
    """Return support-file metadata grouped by skill id in one tenant DB query.

    Every requested skill id is present in the result, including skills without
    support files. Entries are sorted by path.
    """
    entries_by_skill: dict[str, list[SkillFileEntry]] = {skill_id: [] for skill_id in skill_ids}
    if not entries_by_skill:
        return entries_by_skill

    async with session_scope(db, session) as scoped_session:
        rows = await scoped_session.execute(
            sa_text(
                "SELECT skill_id::text, path, octet_length(content) "
                "FROM skill_files "
                "WHERE skill_id = ANY(:skill_ids) "
                "ORDER BY skill_id, path"
            ),
            {"skill_ids": [uuid.UUID(skill_id) for skill_id in entries_by_skill]},
        )
        for skill_id, path, size in rows.all():
            entries_by_skill[skill_id].append(SkillFileEntry(path=path, size=int(size)))
    return entries_by_skill


_SKILL_COLUMNS = (
    "id",
    "name",
    "description",
    "tags",
    "required_tools",
    "required_artifacts",
    "required_skills",
    "created_by_user_id",
    "is_system_skill",
    "created_at",
    "updated_at",
    "revision",
)


def _skill_select_list(*, include_body: bool, include_frontmatter: bool) -> str:
    """Select list over ``skills s``; unloaded body/frontmatter read back as ``NULL``."""
    return ", ".join(
        (
            *(f"s.{column}" for column in _SKILL_COLUMNS),
            "s.available",
            "s.body" if include_body else "NULL AS body",
            "s.frontmatter" if include_frontmatter else "NULL AS frontmatter",
        )
    )


def _row_to_skill(mapping: RowMapping, *, owner_scope: ScopeRef | None) -> Skill:
    return Skill(
        id=str(mapping["id"]),
        name=mapping["name"],
        description=mapping["description"],
        body=mapping["body"],
        tags=tuple(mapping["tags"]),
        required_tools=frozenset(mapping["required_tools"]),
        required_artifacts=frozenset(mapping["required_artifacts"]),
        required_skills=frozenset(mapping["required_skills"]),
        available=mapping["available"],
        created_by_user_id=mapping["created_by_user_id"],
        is_system_skill=mapping["is_system_skill"],
        created_at=mapping["created_at"],
        updated_at=mapping["updated_at"],
        revision=mapping["revision"],
        frontmatter=mapping["frontmatter"],
        owner_scope=owner_scope,
    )


def filter_skills_for_runtime(skills: Sequence[Skill], available_tool_names: frozenset[str]) -> list[Skill]:
    """Keep only skills whose required tools are callable in this run."""
    return [skill for skill in skills if skill.is_available_for_runtime(available_tool_names)]


async def list_skills(
    *,
    db: PostgreSQLSessionPool,
    agent_id: str | None = None,
    scope: list[str] | None = None,
    include_unavailable: bool = False,
    session: AsyncSession | None = None,
    names: list[str] | None = None,
) -> list[Skill]:
    """Skills visible to an agent, sorted by name, without body or frontmatter.

    - ``agent_id=None`` returns every available, active skill in the tenant; with ``agent_id``, only the skills
      actively assigned to that agent.
    - ``include_unavailable`` also returns unavailable skills.
    - ``scope`` is an allowlist intersect (skill ids) for per-call narrowing;
      it can't grant skills the agent isn't already entitled to via the
      ``agent_skills`` junction.
    """
    params: dict[str, Any] = {} if names is None else {"names": names}
    name_filter = "" if names is None else "AND s.name = ANY(CAST(:names AS text[]))"
    availability_filter = "" if include_unavailable else "AND s.available = true"
    columns = _skill_select_list(include_body=False, include_frontmatter=False)
    if agent_id is not None:
        sql = (
            f"SELECT {columns} FROM skills s JOIN agent_skills a ON s.id = a.skill_id "  # noqa: S608  # QRY-5[sql-builder]: `columns` comes from `_SKILL_COLUMNS`; availability/name filters are literals, names bind as :names
            "WHERE a.agent_id = :agent_id AND a.archived_at IS NULL AND s.archived_at IS NULL "
            f"{availability_filter} {name_filter} ORDER BY s.name"
        )
        params["agent_id"] = agent_id
    else:
        sql = (
            f"SELECT {columns} FROM skills s WHERE s.archived_at IS NULL "  # noqa: S608  # QRY-5[sql-builder]: `columns` comes from `_SKILL_COLUMNS`; availability/name filters are literals, names bind as :names
            f"{availability_filter} {name_filter} ORDER BY s.name"
        )
    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(assignment_text(sql), params)
        mappings = [row._mapping for row in result.all()]
        owners = await catalog_owners(scoped_session, "skill", [str(mapping["id"]) for mapping in mappings])

    can_read = catalog_owner_reader()
    catalog = [
        _row_to_skill(mapping, owner_scope=owners[skill_id])
        for mapping in mappings
        if (skill_id := str(mapping["id"])) in owners and can_read(owners[skill_id])
    ]
    if scope is not None:
        allowed = set(scope)
        catalog = [s for s in catalog if s.id in allowed]
    return catalog


async def _readable_skill(
    db: PostgreSQLSessionPool, sql: str, params: dict[str, Any], *, session: AsyncSession | None
) -> Skill | None:
    """Run a single-row skill query and return the row only when the caller may read its owner scope."""
    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(sa_text(sql), params)
        row = result.first()
        if row is None:
            return None
        mapping = row._mapping
        skill_id = str(mapping["id"])
        owners = await catalog_owners(scoped_session, "skill", [skill_id])
    if skill_id not in owners or not can_read_catalog_owner(owners[skill_id]):
        return None
    return _row_to_skill(mapping, owner_scope=owners[skill_id])


async def get_skill_by_id(
    db: PostgreSQLSessionPool,
    skill_id: uuid.UUID,
    *,
    include_unavailable: bool,
    include_body: bool = True,
    session: AsyncSession | None = None,
) -> Skill | None:
    """The active skill with exactly this id (never a name match), with its frontmatter."""
    availability_filter = "" if include_unavailable else "AND s.available = true"
    columns = _skill_select_list(include_body=include_body, include_frontmatter=True)
    sql = f"SELECT {columns} FROM skills s WHERE s.id = :id AND s.archived_at IS NULL {availability_filter}"  # noqa: S608  # QRY-5[sql-builder]: `columns` comes from `_SKILL_COLUMNS`; the availability filter is a literal
    return await _readable_skill(db, sql, {"id": skill_id}, session=session)
