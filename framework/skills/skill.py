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

from dataclasses import dataclass, field

from sqlalchemy import text as sa_text


@dataclass(slots=True)
class Skill:
    """Skill catalog entry."""

    id: str
    name: str
    description: str
    body: str
    tags: list[str] = field(default_factory=list)

    async def load_content(self, db, file_path: str | None = None) -> str:
        """Return the SKILL.md body, or the contents of a support file."""
        if not file_path:
            files = await self._list_file_paths(db)
            if files:
                listing = "\n".join(f"  {f}" for f in files)
                return f"{self.body}\n\n---\nAvailable files (use load_skill with file_path to read):\n{listing}"
            return self.body

        async with db.async_session_factory() as session:
            row = await session.execute(
                sa_text("SELECT content FROM skill_files WHERE skill_id = CAST(:skill_id AS uuid) AND path = :path"),
                {"skill_id": self.id, "path": file_path},
            )
            result = row.first()

        if result is None:
            raise ValueError(f"File '{file_path}' not found for skill '{self.name}'")
        return result[0]

    async def list_files(self, db, directory: str | None = None) -> str:
        """List support files in the skill, optionally narrowed to a sub-directory."""
        files = await self._list_file_paths(db, directory=directory)
        return "\n".join(files) if files else "(no files)"

    async def search_files(self, db, query: str) -> str:
        """Search support file contents; returns up to 20 ``path:line: text`` matches."""
        async with db.async_session_factory() as session:
            rows = await session.execute(
                sa_text("SELECT path, content FROM skill_files WHERE skill_id = CAST(:skill_id AS uuid) ORDER BY path"),
                {"skill_id": self.id},
            )
            files = rows.all()

        query_lower = query.lower()
        results: list[str] = []
        for path, content in files:
            for i, line in enumerate(content.splitlines(), 1):
                if query_lower in line.lower():
                    results.append(f"{path}:{i}: {line.strip()}")
        return "\n".join(results[:20]) if results else f"No matches for '{query}'"

    async def _list_file_rows(self, db, *, directory: str | None = None) -> list[tuple[str, int]]:
        """``(path, byte_size)`` rows for this skill's support files, sorted by path
        (excludes SKILL.md). The byte size is harmless when the caller only wants
        paths and lets ``_list_file_paths`` and ``list_file_entries`` share one
        query + session block."""
        sql = "SELECT path, octet_length(content) FROM skill_files WHERE skill_id = CAST(:skill_id AS uuid)"
        params: dict[str, str] = {"skill_id": self.id}
        if directory:
            sql += " AND path LIKE :prefix"
            params["prefix"] = f"{directory.rstrip('/')}/%"
        sql += " ORDER BY path"
        async with db.async_session_factory() as session:
            rows = await session.execute(sa_text(sql), params)
            return [(path, int(size)) for path, size in rows.all()]

    async def _list_file_paths(self, db, directory: str | None = None) -> list[str]:
        return [path for path, _ in await self._list_file_rows(db, directory=directory)]

    async def list_file_entries(self, db) -> list[dict]:
        """Path + byte size for every support file (excludes SKILL.md), sorted by path."""
        return [{"path": path, "size": size} for path, size in await self._list_file_rows(db)]


def _row_to_skill(row) -> Skill:
    return Skill(
        id=str(row[0]),
        name=row[1],
        description=row[2],
        body=row[3] or "",
        tags=list(row[4] or []),
    )


async def list_skills(
    *,
    db,
    agent_id: str | None = None,
    scope: list[str] | None = None,
) -> list[Skill]:
    """Skills visible to an agent, sorted by name.

    - ``agent_id=None`` returns every active skill in the tenant.
    - ``scope`` is an allowlist intersect (skill ids) for per-call narrowing;
      it can't grant skills the agent isn't already entitled to via the
      ``agent_skills`` junction.
    """
    async with db.async_session_factory() as session:
        if agent_id:
            result = await session.execute(
                sa_text(
                    "SELECT s.id, s.name, s.description, s.body, s.tags "
                    "FROM skills s "
                    "JOIN agent_skills a ON s.id = a.skill_id "
                    "WHERE a.agent_id = :agent_id AND a.is_active = true AND s.is_active = true "
                    "ORDER BY s.name"
                ),
                {"agent_id": agent_id},
            )
        else:
            result = await session.execute(
                sa_text("SELECT id, name, description, body, tags FROM skills WHERE is_active = true ORDER BY name")
            )
        rows = result.all()

    catalog = [_row_to_skill(r) for r in rows]
    if scope is not None:
        allowed = set(scope)
        catalog = [s for s in catalog if s.id in allowed]
    return catalog


async def get_skill(db, id_or_name: str) -> Skill | None:
    """Look up a skill by id (UUID) or name. Tries name first, then id."""
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa_text(
                "SELECT id, name, description, body, tags FROM skills "
                "WHERE (name = :v OR id::text = :v) AND is_active = true "
                "LIMIT 1"
            ),
            {"v": id_or_name},
        )
        result = row.first()
    return _row_to_skill(result) if result else None
