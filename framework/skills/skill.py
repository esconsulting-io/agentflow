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
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
import uuid

from pydantic import JsonValue
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.plugins.contracts import ScopeRef
from framework.services.catalog_ownership import catalog_owners
from framework.services.catalog_scope_policy import can_read_catalog_owner
from framework.skills.frontmatter import validate_skill_frontmatter
from framework.skills.validation import validate_skill_required_artifacts, validate_skill_required_tools
from framework.utils.db_session import session_scope


def search_skill_files(files: Iterable[tuple[str, str]], query: str) -> str:
    """Return every case-insensitive ``path:line: text`` match in file and line order."""
    query_lower = query.lower()
    results = [
        f"{path}:{line_number}: {line.strip()}"
        for path, content in files
        for line_number, line in enumerate(content.splitlines(), 1)
        if query_lower in line.lower()
    ]
    return "\n".join(results) if results else f"No matches for '{query}'"


@dataclass(slots=True)
class Skill:
    """Skill catalog entry."""

    id: str
    name: str
    description: str
    body: str
    tags: list[str] = field(default_factory=list)
    required_tools: frozenset[str] = field(default_factory=frozenset)
    required_artifacts: frozenset[str] = field(default_factory=frozenset)
    is_available_in_catalog: bool = True
    is_registered_to_agent: bool | None = None
    created_by_user_id: str | None = None
    is_system_skill: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None
    revision: int = 1
    frontmatter: dict[str, JsonValue] = field(default_factory=dict)
    owner_scope: ScopeRef | None = None

    @property
    def is_available(self) -> bool:
        if self.is_registered_to_agent is None:
            return self.is_available_in_catalog
        return self.is_available_in_catalog and self.is_registered_to_agent

    def is_available_for_runtime(self, available_tool_names: frozenset[str]) -> bool:
        """Return whether this skill's required tools are callable this run.

        Artifact availability is not checked here: the resource dependency graph
        includes a skill's ``required_artifacts`` with it and omits the skill
        when one of them is unavailable.
        """
        return self.required_tools <= available_tool_names

    async def load_content(self, db, file_path: str | None = None, *, session: AsyncSession | None = None) -> str:
        """Return the SKILL.md body, or the contents of a support file."""
        if not file_path:
            files = await self._list_file_paths(db, session=session)
            return self.body_with_file_listing(files)

        async with session_scope(db, session) as scoped_session:
            row = await scoped_session.execute(
                sa_text("SELECT content FROM skill_files WHERE skill_id = CAST(:skill_id AS uuid) AND path = :path"),
                {"skill_id": self.id, "path": file_path},
            )
            result = row.first()

        if result is None:
            raise ValueError(f"File '{file_path}' not found for skill '{self.name}'")
        return result[0]

    def body_with_file_listing(self, files: Sequence[str]) -> str:
        if not files:
            return self.body
        listing = "\n".join(f"  {path}" for path in files)
        return f"{self.body}\n\n---\nAvailable files (use load_skill with file_path to read):\n{listing}"

    async def list_files(self, db, directory: str | None = None) -> str:
        """List support files in the skill, optionally narrowed to a sub-directory."""
        files = await self._list_file_paths(db, directory=directory)
        return "\n".join(files) if files else "(no files)"

    async def search_files(self, db, query: str) -> str:
        """Search support file contents (excludes SKILL.md); returns every ``path:line: text`` match."""
        async with db.async_session_factory() as session:
            rows = await session.execute(
                sa_text(
                    "SELECT path, content FROM skill_files "
                    "WHERE skill_id = CAST(:skill_id AS uuid) AND path <> 'SKILL.md' ORDER BY path"
                ),
                {"skill_id": self.id},
            )
            files = rows.all()

        return search_skill_files(files, query)

    async def _list_file_rows(
        self, db, *, directory: str | None = None, session: AsyncSession | None = None
    ) -> list[tuple[str, int]]:
        """``(path, byte_size)`` rows for this skill's support files, sorted by path
        (excludes SKILL.md). Used by detail views that display file sizes.
        """
        sql = (
            "SELECT path, octet_length(content) FROM skill_files "
            "WHERE skill_id = CAST(:skill_id AS uuid) AND path <> 'SKILL.md'"
        )
        params: dict[str, str] = {"skill_id": self.id}
        if directory:
            sql += " AND path LIKE :prefix"
            params["prefix"] = f"{directory.rstrip('/')}/%"
        sql += " ORDER BY path"
        async with session_scope(db, session) as scoped_session:
            rows = await scoped_session.execute(sa_text(sql), params)
            return [(path, int(size)) for path, size in rows.all()]

    async def _list_file_paths(
        self, db, directory: str | None = None, *, session: AsyncSession | None = None
    ) -> list[str]:
        sql = "SELECT path FROM skill_files WHERE skill_id = CAST(:skill_id AS uuid) AND path <> 'SKILL.md'"
        params: dict[str, str] = {"skill_id": self.id}
        if directory:
            sql += " AND path LIKE :prefix"
            params["prefix"] = f"{directory.rstrip('/')}/%"
        async with session_scope(db, session) as scoped_session:
            result = await scoped_session.execute(sa_text(sql + " ORDER BY path"), params)
            paths = result.scalars().all()
        return list(paths)

    async def list_file_entries(self, db) -> list[dict]:
        """Path + byte size for every support file (excludes SKILL.md), sorted by path."""
        return [{"path": path, "size": size} for path, size in await self._list_file_rows(db)]


async def list_skill_file_entries(
    db, skill_ids: Sequence[str], *, session: AsyncSession | None = None
) -> dict[str, list[dict]]:
    """Return support-file metadata grouped by skill id in one tenant DB query.

    Every requested skill id is present in the result, including skills without
    support files. Entries are sorted by path and exclude the root ``SKILL.md``
    body, which is stored on the parent ``skills`` row.
    """
    entries_by_skill: dict[str, list[dict]] = {skill_id: [] for skill_id in skill_ids}
    if not entries_by_skill:
        return entries_by_skill

    async with session_scope(db, session) as scoped_session:
        rows = await scoped_session.execute(
            sa_text(
                "SELECT skill_id::text, path, octet_length(content) "
                "FROM skill_files "
                "WHERE skill_id = ANY(:skill_ids) AND path <> 'SKILL.md' "
                "ORDER BY skill_id, path"
            ),
            {"skill_ids": [uuid.UUID(skill_id) for skill_id in entries_by_skill]},
        )
        for skill_id, path, size in rows.all():
            entries_by_skill[skill_id].append({"path": path, "size": int(size)})
    return entries_by_skill


def _row_value(row: Any, key: str, index: int, default: Any = None) -> Any:
    mapping = getattr(row, "_mapping", None)
    if mapping is not None and key in mapping:
        return mapping[key]
    try:
        return row[index]
    except IndexError:
        return default


def _row_to_skill(row, *, owner_scope: ScopeRef | None) -> Skill:
    mapping = row._mapping
    # Requirements gate runtime availability, so a query that omits either column must fail, not read as "none".
    required_tools = frozenset(validate_skill_required_tools(mapping["required_tools"]))
    required_artifacts = frozenset(validate_skill_required_artifacts(mapping["required_artifacts"]))
    return Skill(
        id=str(_row_value(row, "id", 0)),
        name=_row_value(row, "name", 1),
        description=_row_value(row, "description", 2),
        body=_row_value(row, "body", 3) or "",
        tags=list(_row_value(row, "tags", 4, []) or []),
        required_tools=required_tools,
        required_artifacts=required_artifacts,
        is_available_in_catalog=bool(_row_value(row, "is_available_in_catalog", 6, True)),
        is_registered_to_agent=_row_value(row, "is_registered_to_agent", 7),
        created_by_user_id=_row_value(row, "created_by_user_id", 8),
        is_system_skill=bool(_row_value(row, "is_system_skill", 9, False)),
        created_at=_row_value(row, "created_at", 10),
        updated_at=_row_value(row, "updated_at", 11),
        revision=int(_row_value(row, "revision", 12, 1) or 1),
        frontmatter=validate_skill_frontmatter(mapping["frontmatter"]) if "frontmatter" in mapping else {},
        owner_scope=owner_scope,
    )


def filter_skills_for_runtime(skills: Sequence[Skill], available_tool_names: frozenset[str]) -> list[Skill]:
    """Keep only skills whose required tools are callable in this run."""
    return [skill for skill in skills if skill.is_available_for_runtime(available_tool_names)]


async def count_skills_by_agent_ids(db, agent_ids: Sequence[str], *, session=None) -> dict[str, int]:
    """Return enabled, active skill counts for every requested agent."""
    counts = {str(agent_id): 0 for agent_id in agent_ids}
    if not counts:
        return counts

    async with session_scope(db, session) as scoped_session:
        rows = await scoped_session.execute(
            sa_text(
                "SELECT a.agent_id::text, COUNT(*) "
                "FROM agent_skills a JOIN skills s ON s.id = a.skill_id "
                "WHERE a.agent_id = ANY(CAST(:agent_ids AS text[])) "
                "AND a.is_active = true AND s.is_active = true AND s.enabled = true "
                "GROUP BY a.agent_id"
            ),
            {"agent_ids": list(counts)},
        )
        for agent_id, count in rows.all():
            counts[str(agent_id)] = int(count)
    return counts


async def list_skills(
    *,
    db,
    agent_id: str | None = None,
    scope: list[str] | None = None,
    include_disabled: bool = False,
    include_unavailable: bool = False,
    session: AsyncSession | None = None,
    names: list[str] | None = None,
) -> list[Skill]:
    """Skills visible to an agent, sorted by name.

    - ``agent_id=None`` returns every enabled, active skill in the tenant.
    - ``include_unavailable`` retains globally paused metadata for active registrations.
      ``include_disabled`` additionally includes removed agent registrations.
    - ``scope`` is an allowlist intersect (skill ids) for per-call narrowing;
      it can't grant skills the agent isn't already entitled to via the
      ``agent_skills`` junction.
    """
    params = {} if names is None else {"names": names}
    async with session_scope(db, session) as scoped_session:
        if agent_id:
            assignment_filter = "" if include_disabled else "AND a.is_active = true"
            availability_filter = "" if include_disabled or include_unavailable else "AND s.enabled = true"
            name_filter = "" if names is None else "AND s.name = ANY(CAST(:names AS text[]))"
            result = await scoped_session.execute(
                sa_text(
                    "SELECT s.id, s.name, s.description, '' AS body, s.tags, s.required_tools, s.required_artifacts, "
                    "s.enabled AS is_available_in_catalog, "
                    "a.is_active AS is_registered_to_agent, s.created_by_user_id, "
                    "s.is_system_skill, s.created_at, s.updated_at, s.revision, s.owner_scope "
                    "FROM skills s "
                    "JOIN agent_skills a ON s.id = a.skill_id "
                    "WHERE a.agent_id = :agent_id AND s.is_active = true "
                    f"{assignment_filter} {availability_filter} {name_filter} "
                    "ORDER BY s.name"
                ),
                {**params, "agent_id": agent_id},
            )
        else:
            disabled_filter = "" if include_disabled or include_unavailable else "AND enabled = true"
            name_filter = "" if names is None else "AND name = ANY(CAST(:names AS text[]))"
            result = await scoped_session.execute(
                sa_text(
                    "SELECT id, name, description, '' AS body, tags, required_tools, required_artifacts, "
                    "enabled AS is_available_in_catalog, "
                    "NULL AS is_registered_to_agent, "
                    "created_by_user_id, is_system_skill, created_at, updated_at, revision, owner_scope "
                    "FROM skills WHERE is_active = true "
                    f"{disabled_filter} {name_filter} ORDER BY name"
                ),
                params,
            )
        rows = result.all()
        owners = await catalog_owners(scoped_session, "skill", [str(_row_value(row, "id", 0)) for row in rows])

    catalog = [
        _row_to_skill(row, owner_scope=owners[skill_id])
        for row in rows
        if (skill_id := str(_row_value(row, "id", 0))) in owners and can_read_catalog_owner(owners[skill_id])
    ]
    if scope is not None:
        allowed = set(scope)
        catalog = [s for s in catalog if s.id in allowed]
    return catalog


async def get_skill(
    db,
    id_or_name: str,
    *,
    include_disabled: bool = False,
    include_body: bool = True,
    session: AsyncSession | None = None,
) -> Skill | None:
    """One indexed lookup; exact names precede canonical UUIDs."""
    try:
        parsed_id = uuid.UUID(id_or_name)
        canonical_id = id_or_name if str(parsed_id) == id_or_name else None
    except ValueError:
        canonical_id = None
    disabled_filter = "" if include_disabled else "AND enabled = true"
    columns = (
        "id, name, description, " + ("body" if include_body else "'' AS body") + ", tags, required_tools, "
        "required_artifacts, enabled AS is_available_in_catalog, NULL AS is_registered_to_agent, "
        "created_by_user_id, is_system_skill, created_at, updated_at, revision, frontmatter, owner_scope"
    )
    sql = (
        f"SELECT * FROM (SELECT {columns}, 0 AS lookup_priority FROM skills "
        f"WHERE name = :v AND is_active = true {disabled_filter} "
        f"UNION ALL SELECT {columns}, 1 AS lookup_priority FROM skills "
        f"WHERE id = CAST(:id AS uuid) AND is_active = true {disabled_filter}) AS matches "
        "ORDER BY lookup_priority LIMIT 1"
    )
    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(sa_text(sql), {"v": id_or_name, "id": canonical_id})
        row = result.first()
        skill_id = str(_row_value(row, "id", 0)) if row is not None else None
        owners = await catalog_owners(scoped_session, "skill", [skill_id]) if skill_id is not None else {}
    if skill_id is None or skill_id not in owners or not can_read_catalog_owner(owners[skill_id]):
        return None
    return _row_to_skill(row, owner_scope=owners[skill_id])
