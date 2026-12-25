"""Set-based convergence of bundled resources; tenant choices stay authoritative."""

from dataclasses import dataclass
import hashlib
import json
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.artifacts.defaults import ArtifactDefault
from agentflow_core.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from agentflow_core.database.catalog_locks import acquire_locks
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.skills.defaults import SkillDefault
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.sql_identifiers import require_sql_identifiers

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool

logger = get_logger()
_BATCH_SIZE = 256
_DEFAULT_TABLES = frozenset({"skills", "artifacts"})


@dataclass(frozen=True)
class RenderedSkill:
    """A brand-templated skill's body and files rendered for one tenant."""

    body: str
    files: dict[str, str]


async def _upsert_defaults(
    session: AsyncSession, table: Literal["skills", "artifacts"], rows: list[dict[str, Any]], preserved: set[str]
) -> set[str]:
    if not rows:
        return set()
    require_sql_identifiers((table,), allowed=_DEFAULT_TABLES)
    columns = require_sql_identifiers(rows[0])
    updated = tuple(column for column in columns if column not in preserved | {"id"})
    assignments = ", ".join(f"{column} = EXCLUDED.{column}" for column in updated)
    current = ", ".join(f"{table}.{column}" for column in updated)
    proposed = ", ".join(f"EXCLUDED.{column}" for column in updated)
    for offset in range(0, len(rows), _BATCH_SIZE):
        await session.execute(
            text(f"""
                INSERT INTO {table} ({", ".join(columns)})
                SELECT {", ".join("desired." + column for column in columns)}
                FROM jsonb_populate_recordset(NULL::{table}, CAST(:rows AS jsonb)) desired
                WHERE NOT EXISTS (
                    SELECT 1 FROM {table} existing
                    WHERE existing.name = desired.name AND existing.id != desired.id)
                ON CONFLICT (id) DO UPDATE SET {assignments}, updated_at = CURRENT_TIMESTAMP
                WHERE ({current}) IS DISTINCT FROM ({proposed})
            """),  # noqa: S608  # QRY-5[fixed-identifier]: `table` is checked against `_DEFAULT_TABLES`; `columns` and `updated` passed require_sql_identifiers
            {"rows": json.dumps(rows[offset : offset + _BATCH_SIZE])},
        )
    result = await session.execute(
        text(f"SELECT id::text, name FROM {table} WHERE id = ANY(CAST(:ids AS uuid[]))"),  # noqa: S608  # QRY-5[fixed-identifier]: `table` is checked against `_DEFAULT_TABLES` by require_sql_identifiers
        {"ids": [row["id"] for row in rows]},
    )
    actual = {row.id: row.name for row in result}
    accepted = {row["id"] for row in rows if actual.get(row["id"]) == row["name"]}
    for row in rows:
        if row["id"] not in accepted:
            logger.warning(
                f"Skipping system {table} default '{row['name']}' because a tenant row uses that name",
                event="bootstrap.resource_default.name_conflict",
            )
    return accepted


async def _sync_skill_files(session: AsyncSession, skill_ids: set[str], files: dict[tuple[str, str], str]) -> None:
    """Make ``skill_files`` of ``skill_ids`` exactly ``files``, keyed by ``(skill id, path)``.

    Bundled files total megabytes and rarely change, so the stored contents are compared by digest and only the
    files that differ are sent.
    """
    digests = json.dumps(
        [
            {"skill_id": skill_id, "path": path, "digest": hashlib.sha256(content.encode()).hexdigest()}
            for (skill_id, path), content in files.items()
        ]
    )
    await session.execute(
        text("""
            DELETE FROM skill_files f WHERE f.skill_id = ANY(CAST(:ids AS uuid[]))
            AND NOT EXISTS (
                SELECT 1 FROM jsonb_to_recordset(CAST(:files AS jsonb)) AS desired(skill_id uuid, path text)
                WHERE desired.skill_id = f.skill_id AND desired.path = f.path)
        """),
        {"ids": list(skill_ids), "files": digests},
    )
    differing = await session.execute(
        text("""
            SELECT desired.skill_id::text, desired.path
            FROM jsonb_to_recordset(CAST(:files AS jsonb)) AS desired(skill_id uuid, path text, digest text)
            LEFT JOIN skill_files f ON f.skill_id = desired.skill_id AND f.path = desired.path
            WHERE encode(sha256(convert_to(f.content, 'UTF8')), 'hex') IS DISTINCT FROM desired.digest
        """),
        {"files": digests},
    )
    changed = [
        {"skill_id": skill_id, "path": path, "content": files[skill_id, path]} for skill_id, path in differing.tuples()
    ]
    for offset in range(0, len(changed), _BATCH_SIZE):
        await session.execute(
            text("""
                INSERT INTO skill_files (skill_id, path, content)
                SELECT skill_id, path, content FROM jsonb_to_recordset(CAST(:files AS jsonb))
                    AS desired(skill_id uuid, path text, content text)
                ON CONFLICT (skill_id, path) DO UPDATE SET content = EXCLUDED.content
                WHERE skill_files.content IS DISTINCT FROM EXCLUDED.content
            """),
            {"files": json.dumps(changed[offset : offset + _BATCH_SIZE])},
        )


def _stored_skill(default: SkillDefault, rendered_overrides: dict[str, RenderedSkill]) -> RenderedSkill:
    override = rendered_overrides.get(default.id)
    return RenderedSkill(body=default.body, files=default.files) if override is None else override


async def sync_resource_defaults(
    db: "PostgreSQLSessionPool",
    skills: list[SkillDefault],
    artifacts: list[ArtifactDefault],
    rendered_overrides: dict[str, RenderedSkill],
) -> tuple[list[SkillDefault], list[ArtifactDefault]]:
    """Upsert skill and artifact defaults; ``rendered_overrides`` replaces a skill's body and files by skill id."""
    try:
        return await _sync_resource_defaults(db, skills, artifacts, rendered_overrides)
    except IntegrityError as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        # A tenant create of the same name committed after the insert's
        # snapshot. Rerun once: the name check now sees that row and skips only
        # the colliding default instead of failing every default with it.
        logger.warning(
            "Retrying system resource convergence after a concurrent same-name tenant create",
            event="bootstrap.resource_default.convergence_retry",
        )
    return await _sync_resource_defaults(db, skills, artifacts, rendered_overrides)


async def _sync_resource_defaults(
    db: "PostgreSQLSessionPool",
    skills: list[SkillDefault],
    artifacts: list[ArtifactDefault],
    rendered_overrides: dict[str, RenderedSkill],
) -> tuple[list[SkillDefault], list[ArtifactDefault]]:
    if not skills and not artifacts:
        return [], []
    skill_rows = [
        {
            "id": default.id,
            "name": default.name,
            "description": default.description,
            "body": _stored_skill(default, rendered_overrides).body,
            "tags": default.tags,
            "required_tools": default.required_tools,
            "required_artifacts": default.required_artifacts,
            "required_skills": default.required_skills,
            "frontmatter": default.frontmatter,
            "is_system_skill": True,
            "available": True,
            "archived_at": None,
        }
        for default in skills
    ]
    artifact_rows = [
        {
            "id": default.id,
            "name": default.name,
            "description": default.description,
            "body": default.body,
            "label": default.label,
            "icon": default.icon,
            "default_status": default.default_status,
            "in_progress_status": default.in_progress_status,
            "actions": default.actions,
            "requires_review": default.requires_review,
            "review_resolves_on": list(default.review_resolves_on),
            "supports_streaming": default.supports_streaming,
            "display_mode": default.display_mode,
            "summarizer_name": default.summarizer_name,
            "mdx_source": default.mdx_source,
            "example_data": default.example_data,
            "available": True,
            # Bootstrap restores an archived system default (CQ-093: archived_at is the lifecycle column).
            "archived_at": None,
        }
        for default in artifacts
    ]
    # Boundary (QRY-1): owns its transaction so the lock releases before resource grants/provider work, and so
    # ``sync_resource_defaults`` can retry after a unique violation.
    async with session_scope(db, None) as session:
        # Serialize competing resource convergers; release before resource
        # grants/provider work. CRUD writers remain protected by unique names.
        await acquire_locks(session, ["catalog:resources"])
        skill_ids = await _upsert_defaults(session, "skills", skill_rows, {"available"})
        artifact_ids = await _upsert_defaults(session, "artifacts", artifact_rows, {"available"})
        files = {
            (default.id, path): content
            for default in skills
            if default.id in skill_ids
            for path, content in _stored_skill(default, rendered_overrides).files.items()
        }
        if skill_ids:
            await _sync_skill_files(session, skill_ids, files)
        await session.commit()
    return (
        [default for default in skills if default.id in skill_ids],
        [default for default in artifacts if default.id in artifact_ids],
    )
