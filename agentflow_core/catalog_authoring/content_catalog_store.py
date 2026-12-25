"""Store authored skills, knowledge availability and artifact types with their assignment rules."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any, Literal, cast
import uuid

from pydantic import JsonValue
from sqlalchemy import insert, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.artifacts.history import (
    ARTIFACT_DEFINITION_FIELDS,
    ArtifactTypeRevisionConflict,
    archive_artifact_definition,
)
from agentflow_core.catalog_authoring.resource_assignments import ResourceAssignments
from agentflow_core.database import row_mapping
from agentflow_core.database.agent_assignment_store import lock_active_agents_in_session
from agentflow_core.database.base import ArtifactReviewMarkerProjection
from agentflow_core.database.migration_models import ArtifactInstance, ConversationMarker
from agentflow_core.scoping.resource_binding_writes import upsert_scoped_resource_binding_in_session
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool

from agentflow_core.agent_tool_requirements import (
    resource_consumer_agent_ids,
    sync_agent_tool_requirements,
    sync_agents_for_tool_skill,
)
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.catalog.agent_resource_tool_requirements import lock_catalog_resource_assignments
from agentflow_core.catalog_ownership import guard_owned_catalog_write
from agentflow_core.database.catalog_locks import RESOURCE_DEPENDENCY_EDIT_LOCK, acquire_locks, agent_lock_key
from agentflow_core.execution.runtime_sessions import revoke_runtime_snapshots_for_scope_in_session
from agentflow_core.knowledge_errors import KnowledgeBaseQuarantinedError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.catalog_scope import catalog_owner_path
from agentflow_core.plugins.contracts import ScopeRef, ScopeWriteRequest
from agentflow_core.plugins.knowledge_scope import owner_scope_from_columns
from agentflow_core.plugins.scope_lifecycle import validate_scope_writes_in_session
from agentflow_core.skills.history import archive_skill_definition
from agentflow_core.skills.validation import validate_skill_frontmatter
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope

logger = get_logger()

_DB_ARTIFACT_COLUMNS = (
    "id::text, name, description, body, label, icon, default_status, "
    "in_progress_status, actions, requires_review, review_resolves_on, "
    "supports_streaming, display_mode, summarizer_name, render_spec, example_content, mdx_source, example_data, "
    "available, (archived_at IS NULL) AS is_active, "
    "created_by_user_id, created_at, updated_at, owner_scope, revision"
)


def _database_constraint_name(exc: BaseException) -> str | None:
    candidate: object | None = exc
    seen: set[int] = set()
    while isinstance(candidate, BaseException) and id(candidate) not in seen:
        seen.add(id(candidate))
        constraint_name = getattr(candidate, "constraint_name", None)
        if isinstance(constraint_name, str):
            return constraint_name
        candidate = getattr(candidate, "orig", None) or candidate.__cause__ or candidate.__context__
    return None


# ``_upsert_catalog_row`` interpolates its table and column names, so only these tables and columns are accepted.
_CATALOG_UPSERT_COLUMNS: dict[str, frozenset[str]] = {
    "skills": frozenset(
        {
            "name",
            "description",
            "body",
            "tags",
            "required_tools",
            "required_artifacts",
            "required_skills",
            "frontmatter",
            "created_by_user_id",
            "is_system_skill",
            "owner_scope",
            "available",
            "archived_at",
        }
    ),
    "artifacts": frozenset(
        {
            "name",
            "description",
            "body",
            "label",
            "icon",
            "default_status",
            "in_progress_status",
            "actions",
            "requires_review",
            "review_resolves_on",
            "supports_streaming",
            "display_mode",
            "summarizer_name",
            "mdx_source",
            "example_data",
            "created_by_user_id",
            "available",
            "owner_scope",
            "archived_at",
            "revision",
        }
    ),
}


@dataclass(frozen=True, slots=True)
class ContentCatalogStore:
    db: PostgreSQLSessionPool

    @staticmethod
    async def _lock_catalog_resource_agents_in_session(
        session: AsyncSession, resource_type: Literal["skill", "artifact"], resource_id: str
    ) -> list[str]:
        catalog_table = "skills" if resource_type == "skill" else "artifacts"
        result = await session.execute(
            text(f"SELECT id, name FROM {catalog_table} WHERE id = CAST(:resource_id AS uuid) FOR UPDATE"),  # noqa: S608  # QRY-5[fixed-identifier]: catalog_table is one of two literals
            {"resource_id": resource_id},
        )
        row = result.first()
        agent_ids = await resource_consumer_agent_ids(session, resource_type, row.name) if row is not None else []
        await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
        return agent_ids

    async def set_db_knowledge_base_available(
        self,
        knowledge_base_id: str,
        available: bool,
        *,
        session: AsyncSession | None = None,
    ) -> JsonObject | None:
        try:
            async with write_scope(self.db, session) as session:
                await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
                result = await session.execute(
                    text(
                        "WITH target AS ("
                        "  SELECT id, name, available, owner_provider, owner_scope_type, owner_scope_id "
                        "  FROM knowledge_bases "
                        "  WHERE id = CAST(:id AS uuid) AND (published_at IS NOT NULL OR source_index_empty) "
                        "  AND archived_at IS NULL "
                        "  FOR UPDATE"
                        "), updated AS ("
                        "  UPDATE knowledge_bases AS kb "
                        "  SET available = :available, updated_at = CURRENT_TIMESTAMP "
                        "  FROM target "
                        "  WHERE kb.id = target.id "
                        "    AND target.available IS DISTINCT FROM :available "
                        "  RETURNING kb.id::text, kb.name, kb.available, "
                        "    target.owner_provider, target.owner_scope_type, target.owner_scope_id, true AS changed"
                        ") "
                        "SELECT id::text, name, available, owner_provider, owner_scope_type, owner_scope_id, "
                        "  false AS changed FROM target "
                        "WHERE NOT EXISTS (SELECT 1 FROM updated) "
                        "UNION ALL "
                        "SELECT id, name, available, owner_provider, owner_scope_type, owner_scope_id, changed "
                        "FROM updated"
                    ),
                    {"id": knowledge_base_id, "available": available},
                )
                row = result.mappings().first()
                if row:
                    agent_ids = list(
                        (
                            await session.execute(
                                text(
                                    "SELECT r.agent_id FROM agent_knowledge_bases r JOIN agents a ON a.id = r.agent_id "
                                    "WHERE r.knowledge_base_id = CAST(:id AS uuid) "
                                    "AND r.archived_at IS NULL ORDER BY r.agent_id"
                                ),
                                {"id": knowledge_base_id},
                            )
                        ).scalars()
                    )
                    await sync_agent_tool_requirements(self.db, agent_ids=agent_ids, session=session)
                if row and row["changed"]:
                    owner = owner_scope_from_columns(
                        row["owner_provider"],
                        row["owner_scope_type"],
                        row["owner_scope_id"],
                    )
                    if owner is not None:
                        await revoke_runtime_snapshots_for_scope_in_session(
                            session,
                            provider=owner.provider,
                            scope_type=owner.scope_type,
                            scope_id=owner.scope_id,
                        )
                    # Ownerless KBs cannot enter a signed runtime projection,
                    # so they have no runtime authority to revoke.
                if not row:
                    return None
                response = dict(row)
                response.pop("owner_provider", None)
                response.pop("owner_scope_type", None)
                response.pop("owner_scope_id", None)
                return response
        except SQLAlchemyError as e:
            e.add_note(f"Failed to set knowledge base {knowledge_base_id!r} available={available}")
            if available and _database_constraint_name(e) == "knowledge_base_quarantine_enablement":
                raise KnowledgeBaseQuarantinedError(
                    "Ownerless quarantined knowledge bases require reviewed ownership recovery before enablement"
                ) from e
            raise

    async def _upsert_catalog_row(
        self,
        session: AsyncSession,
        *,
        table: str,
        row_id: str,
        fields: JsonObject,
        jsonb_fields: frozenset[str] = frozenset(),
        update_fields: frozenset[str] | None = None,
    ) -> None:
        allowed_columns = _CATALOG_UPSERT_COLUMNS.get(table)
        if allowed_columns is None or not allowed_columns.issuperset(fields):
            raise ValueError(f"Unknown catalog upsert table or columns: {table!r} {sorted(fields)}")
        update_columns = update_fields if update_fields is not None else frozenset(fields)
        columns = ["id", *fields.keys()]
        values = [
            "CAST(:id AS uuid)",
            *[f"CAST(:{column} AS jsonb)" if column in jsonb_fields else f":{column}" for column in fields],
        ]
        updates = [f"{column} = EXCLUDED.{column}" for column in fields if column in update_columns]
        updates.append("updated_at = CURRENT_TIMESTAMP")
        await session.execute(
            text(
                f"INSERT INTO {table} ({', '.join(columns)}) "  # noqa: S608  # QRY-5[fixed-identifier]: table and columns checked against _CATALOG_UPSERT_COLUMNS
                f"VALUES ({', '.join(values)}) "
                f"ON CONFLICT (id) DO UPDATE SET {', '.join(updates)}"
            ),
            {"id": row_id, **fields},
        )

    async def upsert_db_skill(
        self,
        *,
        id: str,
        name: str,
        description: str,
        body: str,
        tags: list[str] | None = None,
        required_tools: list[str] | None = None,
        required_artifacts: list[str] | None = None,
        required_skills: list[str] | None = None,
        frontmatter: dict[str, JsonValue] | None = None,
        files: dict[str, str] | None = None,
        created_by_user_id: str | None = None,
        is_system_skill: bool = False,
        creation_scope_path: tuple[ScopeRef, ...] = (),
        agent_ids: Sequence[str] = (),
        session: AsyncSession | None = None,
    ) -> JsonObject:
        """Idempotent upsert of a skill row + its support files, assigned to ``agent_ids`` in the same transaction.

        Used by both bootstrap (framework defaults) and tenant CRUD. ``creation_scope_path`` is the selected scope
        path; ``catalog_owner_path`` decides whether it owns the skill. Raises ``AgentsNotFoundError`` (and writes
        nothing) when any of ``agent_ids`` is not an active agent.
        """
        owner_path = catalog_owner_path(creation_scope_path)
        try:
            async with write_scope(self.db, session) as session:
                await guard_owned_catalog_write(
                    session, "skill", id, owner_scope=owner_path[-1] if owner_path else None
                )
                await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
                await lock_catalog_resource_assignments(session, tool_names=required_tools or ())
                await self._upsert_catalog_row(
                    session,
                    table="skills",
                    row_id=id,
                    fields={
                        "name": name,
                        "description": description,
                        "body": body,
                        "tags": json.dumps(list(tags or [])),
                        "required_tools": json.dumps(list(required_tools or [])),
                        "required_artifacts": json.dumps(list(required_artifacts or [])),
                        "required_skills": json.dumps(list(required_skills or [])),
                        "frontmatter": json.dumps(
                            validate_skill_frontmatter({} if frontmatter is None else frontmatter)
                        ),
                        "created_by_user_id": created_by_user_id,
                        "is_system_skill": is_system_skill,
                        "owner_scope": json.dumps(owner_path[-1].model_dump()) if owner_path else None,
                        "available": True,
                        "archived_at": None,
                    },
                    jsonb_fields=frozenset(
                        {
                            "tags",
                            "required_tools",
                            "required_artifacts",
                            "required_skills",
                            "frontmatter",
                            "owner_scope",
                        }
                    ),
                    update_fields=frozenset(
                        {
                            "name",
                            "description",
                            "body",
                            "tags",
                            "required_tools",
                            "required_artifacts",
                            "required_skills",
                            "frontmatter",
                            "is_system_skill",
                            "archived_at",
                        }
                    ),
                )

                if files is not None:
                    await session.execute(
                        text("DELETE FROM skill_files WHERE skill_id = CAST(:id AS uuid)"),
                        {"id": id},
                    )
                    if files:
                        await session.execute(
                            text(
                                "INSERT INTO skill_files (skill_id, path, content) "
                                "VALUES (CAST(:id AS uuid), :path, :content)"
                            ),
                            [{"id": id, "path": path, "content": content} for path, content in files.items()],
                        )

                if owner_path:
                    root, leaf = owner_path[0], owner_path[-1]
                    creation = {
                        "scoped_creation": True,
                        "scoped_creation_scope_type": leaf.scope_type,
                        "scoped_creation_scope_id": leaf.scope_id,
                    }
                    # Skills remain available in the tenant catalog so runtime
                    # assignments can load them. Scope decisions narrow that
                    # baseline: siblings inherit the exclusion, descendants of
                    # the creation scope inherit its explicit inclusion.
                    if root != leaf:
                        await upsert_scoped_resource_binding_in_session(
                            session,
                            provider=root.provider,
                            scope_type=root.scope_type,
                            scope_id=root.scope_id,
                            resource_type="skill",
                            resource_id=id,
                            binding_action="remove",
                            binding_document={**creation, "enabled": False},
                        )
                    await upsert_scoped_resource_binding_in_session(
                        session,
                        provider=leaf.provider,
                        scope_type=leaf.scope_type,
                        scope_id=leaf.scope_id,
                        resource_type="skill",
                        resource_id=id,
                        binding_action="add",
                        binding_document={**creation, "enabled": True},
                    )

                if agent_ids:
                    await ResourceAssignments(self.db).assign_skill_to_agents(list(agent_ids), id, session=session)
                await sync_agents_for_tool_skill(self.db, name, session=session)
                return await self.get_db_skill(id=id, include_unavailable=True, session=session) or {}
        except SQLAlchemyError as e:
            e.add_note(f"Failed to upsert skill {id!r}")
            raise

    async def get_db_skill(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        include_unavailable: bool = False,
        session: AsyncSession | None = None,
    ) -> JsonObject | None:
        if not (id or name):
            raise ValueError("get_db_skill requires id= or name=")
        try:
            async with session_scope(self.db, session) as session:
                availability_filter = "" if include_unavailable else " AND available = true"
                if id:
                    result = await session.execute(
                        text(
                            "SELECT id::text, name, description, body, tags, required_tools, required_artifacts, "
                            "required_skills, available, "
                            "created_by_user_id, is_system_skill, created_at, updated_at, revision, frontmatter "
                            "FROM skills WHERE id = CAST(:id AS uuid) AND archived_at IS NULL" + availability_filter
                        ),
                        {"id": id},
                    )
                else:
                    result = await session.execute(
                        text(
                            "SELECT id::text, name, description, body, tags, required_tools, required_artifacts, "
                            "required_skills, available, "
                            "created_by_user_id, is_system_skill, created_at, updated_at, revision, frontmatter "
                            "FROM skills WHERE name = :name AND archived_at IS NULL" + availability_filter
                        ),
                        {"name": name},
                    )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get skill (id={id!r}, name={name!r})")
            raise

    async def create_db_skill(
        self,
        *,
        name: str,
        description: str,
        body: str,
        tags: list[str] | None = None,
        required_tools: list[str] | None = None,
        required_artifacts: list[str] | None = None,
        required_skills: list[str] | None = None,
        frontmatter: dict[str, JsonValue] | None = None,
        files: dict[str, str] | None = None,
        created_by_user_id: str | None,
        creation_scope_path: tuple[ScopeRef, ...] = (),
        agent_ids: Sequence[str] = (),
        session: AsyncSession | None = None,
    ) -> JsonObject:
        return await self.upsert_db_skill(
            id=str(uuid.uuid4()),
            name=name,
            description=description,
            body=body,
            tags=tags,
            required_tools=required_tools,
            required_artifacts=required_artifacts,
            required_skills=required_skills,
            frontmatter=frontmatter,
            files=files,
            created_by_user_id=created_by_user_id,
            is_system_skill=False,
            creation_scope_path=creation_scope_path,
            agent_ids=agent_ids,
            session=session,
        )

    async def update_db_skill(
        self,
        skill_id: str,
        *,
        description: str | None = None,
        body: str | None = None,
        tags: list[str] | None = None,
        required_tools: list[str] | None = None,
        required_artifacts: list[str] | None = None,
        required_skills: list[str] | None = None,
        frontmatter: dict[str, JsonValue] | None = None,
        upsert_files: dict[str, str] | None = None,
        delete_file_paths: list[str] | None = None,
        available: bool | None = None,
        actor_user_id: str | None = None,
        expected_revision: int | None = None,
        session: AsyncSession | None = None,
    ) -> JsonObject | None:
        """Apply the given changes in one transaction; ``None`` when the skill is gone or the revision moved."""
        sets: list[str] = []
        params: JsonObject = {"id": skill_id}
        where_parts = ["id = CAST(:id AS uuid)", "archived_at IS NULL"]
        if expected_revision is not None:
            where_parts.append("revision = :expected_revision")
            params["expected_revision"] = expected_revision
        if description is not None:
            sets.append("description = :description")
            params["description"] = description
        if body is not None:
            sets.append("body = :body")
            params["body"] = body
        if tags is not None:
            sets.append("tags = CAST(:tags AS jsonb)")
            params["tags"] = json.dumps(list(tags))
        if required_tools is not None:
            sets.append("required_tools = CAST(:required_tools AS jsonb)")
            params["required_tools"] = json.dumps(list(required_tools))
        if required_artifacts is not None:
            sets.append("required_artifacts = CAST(:required_artifacts AS jsonb)")
            params["required_artifacts"] = json.dumps(list(required_artifacts))
        if required_skills is not None:
            sets.append("required_skills = CAST(:required_skills AS jsonb)")
            params["required_skills"] = json.dumps(list(required_skills))
        changes_requirements = (
            required_tools is not None or required_artifacts is not None or required_skills is not None
        )
        if frontmatter is not None:
            sets.append("frontmatter = CAST(:frontmatter AS jsonb)")
            params["frontmatter"] = json.dumps(validate_skill_frontmatter(frontmatter))
        changes_definition = bool(sets or upsert_files or delete_file_paths)
        if available is not None:
            sets.append("available = :available")
            params["available"] = available

        if not sets and upsert_files is None and delete_file_paths is None:
            return await self.get_db_skill(id=skill_id, include_unavailable=True, session=session)

        try:
            async with write_scope(self.db, session) as session:
                await guard_owned_catalog_write(session, "skill", skill_id)
                if changes_requirements or available is not None:
                    await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
                consumer_agent_ids = (
                    await self._lock_catalog_resource_agents_in_session(session, "skill", skill_id)
                    if available is not None
                    else []
                )
                lock = await session.execute(
                    text(
                        "SELECT name, revision, is_system_skill FROM skills "
                        "WHERE id = CAST(:id AS uuid) AND archived_at IS NULL FOR UPDATE"
                    ),
                    {"id": skill_id},
                )
                current = lock.first()
                if current is None or (expected_revision is not None and current.revision != expected_revision):
                    return None
                if changes_definition and not current.is_system_skill:
                    await archive_skill_definition(session, skill_id, actor_user_id)
                if required_tools is not None:
                    await lock_catalog_resource_assignments(session, tool_names=required_tools)
                if sets:
                    sets.append("updated_at = CURRENT_TIMESTAMP")
                    sets.append("revision = revision + 1")
                    await session.execute(
                        text(f"UPDATE skills SET {', '.join(sets)} WHERE {' AND '.join(where_parts)}"),  # noqa: S608  # QRY-5[literal-fragment]: literal SET/WHERE fragments built here; values are bind params
                        params,
                    )
                if upsert_files:
                    await session.execute(
                        text(
                            "INSERT INTO skill_files (skill_id, path, content) "
                            "SELECT CAST(:id AS uuid), key, value FROM jsonb_each_text(CAST(:files AS jsonb)) "
                            "ON CONFLICT (skill_id, path) DO UPDATE SET content = EXCLUDED.content, "
                            "updated_at = CURRENT_TIMESTAMP"
                        ),
                        {"id": skill_id, "files": json.dumps(upsert_files)},
                    )
                if delete_file_paths:
                    await session.execute(
                        text(
                            "DELETE FROM skill_files WHERE skill_id = CAST(:id AS uuid) "
                            "AND path = ANY(CAST(:paths AS text[]))"
                        ),
                        {"id": skill_id, "paths": delete_file_paths},
                    )
                if (upsert_files or delete_file_paths) and not sets:
                    await session.execute(
                        text(
                            "UPDATE skills SET updated_at = CURRENT_TIMESTAMP, revision = revision + 1 "  # noqa: S608  # QRY-5[literal-fragment]: literal WHERE fragments built here; values are bind params
                            f"WHERE {' AND '.join(where_parts)}"
                        ),
                        params,
                    )
                if changes_requirements:
                    await sync_agents_for_tool_skill(self.db, current.name, session=session)
                if available is not None:
                    await sync_agent_tool_requirements(self.db, agent_ids=consumer_agent_ids, session=session)
                return await self.get_db_skill(id=skill_id, include_unavailable=True, session=session)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update skill {skill_id!r}")
            raise

    async def delete_db_skill(self, skill_id: str, *, session: AsyncSession | None = None) -> bool:
        try:
            async with write_scope(self.db, session) as session:
                await guard_owned_catalog_write(session, "skill", skill_id)
                await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
                agent_ids = await self._lock_catalog_resource_agents_in_session(session, "skill", skill_id)
                result = await session.execute(
                    text(
                        "UPDATE skills SET archived_at = COALESCE(archived_at, CURRENT_TIMESTAMP), "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = CAST(:id AS uuid)"
                    ),
                    {"id": skill_id},
                )
                await sync_agent_tool_requirements(self.db, agent_ids=agent_ids, session=session)
                return cast(CursorResult[Any], result).rowcount > 0  # stubs type DML execute() as Result
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete skill {skill_id!r}")
            raise

    async def upsert_db_artifact(
        self,
        *,
        id: str,
        name: str,
        description: str,
        body: str,
        label: str,
        icon: str,
        default_status: str = "Draft",
        in_progress_status: str = "",
        actions: dict[str, str | None] | None = None,
        requires_review: bool = False,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool = True,
        display_mode: str = "panel",
        summarizer_name: str | None = None,
        mdx_source: str | None = None,
        example_data: JsonObject | None = None,
        created_by_user_id: str | None = None,
        available: bool = True,
        owner_scope: ScopeRef | None = None,
        agent_ids: Sequence[str] = (),
        session: AsyncSession | None = None,
    ) -> JsonObject:
        """Idempotent upsert of an artifact catalog row, assigned to ``agent_ids`` in the same transaction."""
        try:
            async with write_scope(self.db, session) as session:
                if owner_scope is not None:
                    await validate_scope_writes_in_session(session, (ScopeWriteRequest(scope=owner_scope),))
                await guard_owned_catalog_write(session, "artifact_type", id, owner_scope=owner_scope)
                await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
                bound_agent_ids = await self._lock_catalog_resource_agents_in_session(session, "artifact", id)
                fields = {
                    "name": name,
                    "description": description,
                    "body": body,
                    "label": label,
                    "icon": icon,
                    "default_status": default_status,
                    "in_progress_status": in_progress_status,
                    "actions": json.dumps(actions or {}),
                    "requires_review": requires_review,
                    "review_resolves_on": json.dumps(list(review_resolves_on or ())),
                    "supports_streaming": supports_streaming,
                    "display_mode": display_mode,
                    "summarizer_name": summarizer_name,
                    "mdx_source": mdx_source,
                    "example_data": json.dumps(example_data) if example_data is not None else None,
                    "created_by_user_id": created_by_user_id,
                    "available": available,
                    "owner_scope": json.dumps(owner_scope.model_dump()) if owner_scope is not None else None,
                    # Upserting an archived id restores it.
                    "archived_at": None,
                }
                previous = await self.get_db_artifact(
                    id=id, include_unavailable=True, include_archived=True, session=session
                )
                if previous is not None and previous["created_by_user_id"] is not None:
                    incoming = {
                        **fields,
                        "actions": actions or {},
                        "review_resolves_on": list(review_resolves_on or ()),
                        "example_data": example_data,
                    }
                    if any(previous[key] != incoming[key] for key in ARTIFACT_DEFINITION_FIELDS if key in incoming):
                        await archive_artifact_definition(session, previous, None)
                        fields["revision"] = previous["revision"] + 1
                await self._upsert_catalog_row(
                    session,
                    table="artifacts",
                    row_id=id,
                    fields=fields,
                    jsonb_fields=frozenset(
                        {
                            "actions",
                            "review_resolves_on",
                            "example_data",
                            "owner_scope",
                        }
                    ),
                    update_fields=frozenset({"revision"} if "revision" in fields else ())
                    | frozenset(
                        {
                            "name",
                            "description",
                            "body",
                            "label",
                            "icon",
                            "default_status",
                            "in_progress_status",
                            "actions",
                            "requires_review",
                            "review_resolves_on",
                            "supports_streaming",
                            "display_mode",
                            "summarizer_name",
                            "mdx_source",
                            "example_data",
                            "archived_at",
                        }
                    ),
                )
                await sync_agent_tool_requirements(self.db, agent_ids=bound_agent_ids, session=session)
                if agent_ids:
                    await lock_active_agents_in_session(session, agent_ids)
                    for agent_id in agent_ids:
                        await ResourceAssignments(self.db).assign_artifact(agent_id, id, session=session)
                artifact = await self.get_db_artifact(id=id, include_unavailable=True, session=session)
            if artifact is None:
                raise RuntimeError(f"Upserted artifact {id!r} not found")
            return artifact
        except SQLAlchemyError as e:
            e.add_note(f"Failed to upsert artifact {id!r}")
            raise

    async def get_db_artifact(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        include_unavailable: bool = False,
        include_archived: bool = False,
        session: AsyncSession | None = None,
    ) -> JsonObject | None:
        if not (id or name):
            raise ValueError("get_db_artifact requires id= or name=")
        try:
            async with session_scope(self.db, session) as session:
                availability_filter = "" if include_unavailable else " AND available = true"
                active_filter = "" if include_archived else " AND archived_at IS NULL"
                if id:
                    result = await session.execute(
                        text(
                            f"SELECT {_DB_ARTIFACT_COLUMNS} FROM artifacts "  # noqa: S608  # QRY-5[literal-fragment]: _DB_ARTIFACT_COLUMNS constant and literal filters
                            "WHERE id = CAST(:id AS uuid)" + active_filter + availability_filter
                        ),
                        {"id": id},
                    )
                else:
                    result = await session.execute(
                        text(
                            f"SELECT {_DB_ARTIFACT_COLUMNS} FROM artifacts WHERE name = :name"  # noqa: S608  # QRY-5[literal-fragment]: _DB_ARTIFACT_COLUMNS constant and literal filters
                            + active_filter
                            + availability_filter
                            + " ORDER BY (archived_at IS NULL) DESC, updated_at DESC LIMIT 1"
                        ),
                        {"name": name},
                    )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get artifact (id={id!r}, name={name!r})")
            raise

    async def create_db_artifact(
        self,
        *,
        name: str,
        description: str,
        body: str,
        label: str,
        icon: str = "sparkles",
        default_status: str = "Draft",
        in_progress_status: str = "",
        actions: dict[str, str | None] | None = None,
        requires_review: bool = False,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool = True,
        display_mode: str = "panel",
        summarizer_name: str | None = None,
        mdx_source: str | None = None,
        example_data: JsonObject | None = None,
        created_by_user_id: str | None,
        available: bool,
        owner_scope: ScopeRef | None = None,
        agent_ids: Sequence[str] = (),
        session: AsyncSession | None = None,
    ) -> JsonObject:
        return await self.upsert_db_artifact(
            id=str(uuid.uuid4()),
            name=name,
            description=description,
            body=body,
            label=label,
            icon=icon,
            default_status=default_status,
            in_progress_status=in_progress_status,
            actions=actions,
            requires_review=requires_review,
            review_resolves_on=review_resolves_on,
            supports_streaming=supports_streaming,
            display_mode=display_mode,
            summarizer_name=summarizer_name,
            mdx_source=mdx_source,
            example_data=example_data,
            created_by_user_id=created_by_user_id,
            available=available,
            owner_scope=owner_scope,
            agent_ids=agent_ids,
            session=session,
        )

    async def _update_db_artifact_in_session(
        self,
        session: AsyncSession,
        artifact_id: str,
        *,
        description: str | None = None,
        body: str | None = None,
        label: str | None = None,
        icon: str | None = None,
        default_status: str | None = None,
        in_progress_status: str | None = None,
        actions: dict[str, str | None] | None = None,
        requires_review: bool | None = None,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool | None = None,
        display_mode: str | None = None,
        summarizer_name: str | None = None,
        mdx_source: str | None = None,
        example_data: JsonObject | None = None,
        available: bool | None = None,
        expected_revision: int | None = None,
        actor_user_id: str | None = None,
        clear_summarizer_name: bool = False,
    ) -> JsonObject | None:
        await guard_owned_catalog_write(session, "artifact_type", artifact_id)
        consumer_agent_ids: list[str] = []
        if available is not None:
            await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
            consumer_agent_ids = await self._lock_catalog_resource_agents_in_session(session, "artifact", artifact_id)
        locked = (
            (
                await session.execute(
                    text(
                        f"SELECT {_DB_ARTIFACT_COLUMNS} FROM artifacts "  # noqa: S608  # QRY-5[module-constant]: _DB_ARTIFACT_COLUMNS module constant
                        "WHERE id=CAST(:id AS uuid) AND archived_at IS NULL FOR UPDATE"
                    ),
                    {"id": artifact_id},
                )
            )
            .mappings()
            .first()
        )
        if locked is None:
            return None
        if expected_revision is not None and locked["revision"] != expected_revision:
            raise ArtifactTypeRevisionConflict(locked["revision"])
        sets: list[str] = []
        params: JsonObject = {"id": artifact_id}
        if description is not None:
            sets.append("description = :description")
            params["description"] = description
        if body is not None:
            sets.append("body = :body")
            params["body"] = body
        if label is not None:
            sets.append("label = :label")
            params["label"] = label
        if icon is not None:
            sets.append("icon = :icon")
            params["icon"] = icon
        if default_status is not None:
            sets.append("default_status = :default_status")
            params["default_status"] = default_status
        if in_progress_status is not None:
            sets.append("in_progress_status = :in_progress_status")
            params["in_progress_status"] = in_progress_status
        if actions is not None:
            sets.append("actions = CAST(:actions AS jsonb)")
            params["actions"] = json.dumps(actions)
        if requires_review is not None:
            sets.append("requires_review = :requires_review")
            params["requires_review"] = requires_review
        if review_resolves_on is not None:
            sets.append("review_resolves_on = CAST(:review_resolves_on AS jsonb)")
            params["review_resolves_on"] = json.dumps(list(review_resolves_on))
        if supports_streaming is not None:
            sets.append("supports_streaming = :supports_streaming")
            params["supports_streaming"] = supports_streaming
        if display_mode is not None:
            sets.append("display_mode = :display_mode")
            params["display_mode"] = display_mode
        if summarizer_name is not None:
            sets.append("summarizer_name = :summarizer_name")
            params["summarizer_name"] = summarizer_name
        elif clear_summarizer_name:
            sets.append("summarizer_name = NULL")
        if mdx_source is not None:
            sets.append("mdx_source = :mdx_source")
            params["mdx_source"] = mdx_source
        if example_data is not None:
            sets.append("example_data = CAST(:example_data AS jsonb)")
            params["example_data"] = json.dumps(example_data)
        changes_definition = bool(sets)
        if available is not None:
            sets.append("available = :available")
            params["available"] = available
        if not sets:
            return dict(locked)
        sets.append("updated_at = CURRENT_TIMESTAMP")
        if changes_definition and locked["created_by_user_id"] is not None:
            await archive_artifact_definition(session, dict(locked), actor_user_id)
            sets.append("revision = revision + 1")

        result = await session.execute(
            text(
                f"UPDATE artifacts SET {', '.join(sets)} "  # noqa: S608  # QRY-5[literal-fragment]: literal SET fragments built here; values are bind params
                "WHERE id = CAST(:id AS uuid) AND archived_at IS NULL "
                f"RETURNING {_DB_ARTIFACT_COLUMNS}"
            ),
            params,
        )
        row = result.mappings().first()
        if row is not None and available is not None:
            await sync_agent_tool_requirements(self.db, agent_ids=consumer_agent_ids, session=session)
        return dict(row) if row else None

    async def _archive_db_artifact_in_session(
        self,
        session: AsyncSession,
        artifact_id: str,
    ) -> bool:
        await guard_owned_catalog_write(session, "artifact_type", artifact_id)
        await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
        agent_ids = await self._lock_catalog_resource_agents_in_session(session, "artifact", artifact_id)
        result = await session.execute(
            text(
                """
                UPDATE artifacts
                SET archived_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = CAST(:id AS uuid)
                    AND archived_at IS NULL
                RETURNING id;
                """
            ),
            {"id": artifact_id},
        )
        archived = result.first() is not None
        if archived:
            await sync_agent_tool_requirements(self.db, agent_ids=agent_ids, session=session)
        return archived

    @staticmethod
    async def _resolve_artifact_review_markers_in_session(
        session: AsyncSession,
        artifact_type: str,
    ) -> list[str]:
        now = utc_now_aware()
        result = await session.execute(
            text(
                """
                UPDATE conversation_markers AS markers
                   SET state = 'resolved',
                       resolved_at = :now,
                       updated_at = :now
                 WHERE markers.kind = 'needs_review'
                   AND markers.state = 'active'
                   AND markers.source_type = 'artifact'
                   AND markers.source_id IS NOT NULL
                   AND EXISTS (
                       SELECT 1
                         FROM artifact_instances AS artifacts
                        WHERE artifacts.id = markers.source_id
                          AND artifacts.artifact_type = :artifact_type
                   )
                RETURNING markers.conversation_id
                """
            ),
            {"artifact_type": artifact_type, "now": now},
        )
        return [row[0] for row in result.fetchall()]

    async def _reproject_artifact_review_markers_in_session(
        self,
        session: AsyncSession,
        artifact_type: str,
        projection: ArtifactReviewMarkerProjection,
    ) -> set[str]:
        projector = projection.projector
        if projector is None:
            raise ValueError("Review marker reprojection requires a projector")
        result = await session.execute(
            select(ArtifactInstance)
            .where(
                ArtifactInstance.artifact_type == artifact_type,
                ArtifactInstance.draft_owner_call_id.is_(None),
            )
            .order_by(ArtifactInstance.id)
            .with_for_update()
        )
        db_artifacts = result.scalars().all()
        resolved_by_event: set[str] = set()
        if projection.review_resolves_on:
            event_result = await session.execute(
                text(
                    """
                    SELECT DISTINCT instance.id
                    FROM artifact_instances AS instance
                    JOIN conversation_parts AS part
                      ON part.conversation_id = instance.conversation_id
                     AND part.extra_metadata->>'artifact_id' = instance.id
                    WHERE instance.artifact_type = :artifact_type
                      AND part.part_type = 'system_event'
                      AND part.replaced_at IS NULL
                      AND part.extra_metadata->>'trigger_type' = 'artifact_action'
                      AND CAST(:review_resolves_on AS jsonb)
                          ? (part.extra_metadata->>'artifact_action')
                      AND part.started_at >= instance.updated_at
                    """
                ),
                {
                    "artifact_type": artifact_type,
                    "review_resolves_on": json.dumps(sorted(projection.review_resolves_on)),
                },
            )
            resolved_by_event = {row[0] for row in event_result.fetchall()}

        event_resolver = min(projection.review_resolves_on, default=None)
        artifacts = []
        for db_artifact in db_artifacts:
            artifact = row_mapping.artifact_to_data(db_artifact)
            if artifact.id in resolved_by_event and event_resolver is not None:
                artifact = artifact.model_copy(update={"state": {**artifact.state, event_resolver: True}})
            artifacts.append(artifact)
        if not artifacts:
            return set()

        # Every review marker of the type's artifacts, locked in one statement (artifact locks are already held).
        marker_result = await session.execute(
            select(ConversationMarker)
            .where(
                ConversationMarker.kind == "needs_review",
                ConversationMarker.source_type == "artifact",
                ConversationMarker.source_id.in_(
                    select(ArtifactInstance.id).where(
                        ArtifactInstance.artifact_type == artifact_type,
                        ArtifactInstance.draft_owner_call_id.is_(None),
                    )
                ),
            )
            .order_by(ConversationMarker.id)
            .with_for_update()
        )
        markers = {
            (cast(str, marker.conversation_id), cast(str, marker.source_id)): marker
            for marker in marker_result.scalars().all()
        }
        changed_conversations: set[str] = set()
        inserts: list[JsonObject] = []
        updates: list[JsonObject] = []
        for artifact in artifacts:
            if artifact.draft is not None:
                continue
            db_marker = markers.get((artifact.conversation_id, artifact.id))
            existing = row_mapping.conversation_marker_to_data(db_marker) if db_marker is not None else None
            marker = projector(artifact, existing)
            if marker is None or marker == existing:
                continue
            ArtifactStore.validate_projected_review_marker(artifact, marker, db_marker)
            (inserts if db_marker is None else updates).append(marker.model_dump())
            changed_conversations.add(artifact.conversation_id)
        if inserts:
            await session.execute(insert(ConversationMarker), inserts)
        if updates:
            await session.execute(update(ConversationMarker), updates)
        return changed_conversations

    async def update_artifact_type_in_session(
        self,
        session: AsyncSession,
        artifact_id: str,
        artifact_type: str,
        review_marker_projection_factory: Callable[[JsonObject], ArtifactReviewMarkerProjection] | None,
        **artifact_updates: Any,
    ) -> tuple[JsonObject | None, set[str]]:
        """Update the catalog and review markers; caller commits before notifying returned conversations."""
        changed_conversations: set[str] = set()
        row = await self._update_db_artifact_in_session(
            session,
            artifact_id,
            **artifact_updates,
        )
        if row is None:
            return None, set()
        if review_marker_projection_factory is not None:
            projection = review_marker_projection_factory(row)
            if projection.artifact_type != artifact_type or projection.catalog_updated_at != row["updated_at"]:
                raise ValueError("Artifact review marker projection does not match the updated catalog row")
            if projection.projector is None:
                conversation_ids = await self._resolve_artifact_review_markers_in_session(
                    session,
                    artifact_type,
                )
                changed_conversations = set(conversation_ids)
            else:
                changed_conversations = await self._reproject_artifact_review_markers_in_session(
                    session,
                    artifact_type,
                    projection,
                )
        return row, changed_conversations

    async def archive_artifact_type_in_session(
        self, session: AsyncSession, artifact_id: str, artifact_type: str
    ) -> tuple[bool, list[str]]:
        """Archive the catalog and resolve review markers; caller commits before notifying."""
        archived = await self._archive_db_artifact_in_session(session, artifact_id)
        conversation_ids = (
            await self._resolve_artifact_review_markers_in_session(session, artifact_type) if archived else []
        )
        return archived, conversation_ids
