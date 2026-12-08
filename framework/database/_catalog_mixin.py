# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

from collections.abc import Callable, Sequence
import json
from typing import Any, Literal, cast
import uuid

from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.artifacts.history import (
    ARTIFACT_DEFINITION_FIELDS,
    ArtifactTypeRevisionConflict,
    archive_artifact_definition,
)
from framework.database._mixin_contract import ContentCatalogHost
from framework.database.errors import AgentsNotFoundError
from framework.execution.runtime_sessions import revoke_runtime_snapshots_for_scope_in_session
from framework.guardrails.definition import GuardrailDefinition
from framework.knowledge.exceptions import KnowledgeBaseQuarantinedError
from framework.knowledge.scope_policy import owner_scope_from_columns
from framework.logging.enhanced_logger import get_logger
from framework.mentions.assignments import (
    AGENT_MENTION_TYPE_KEYS_METADATA_KEY,
    mention_type_keys_from_metadata,
    selection_with,
)
from framework.plugins.contracts import ScopeRef, ScopeWriteRequest
from framework.services.agent_resource_tool_requirements import lock_catalog_resource_assignments
from framework.services.agent_tool_requirements import (
    resource_consumer_agent_ids,
    sync_agent_tool_requirements,
    sync_agents_for_tool_skill,
)
from framework.services.catalog_agent_associations import AgentRef
from framework.services.catalog_ownership import guard_owned_catalog_write
from framework.services.catalog_scope_policy import catalog_owner_path
from framework.services.execution_locks import RESOURCE_DEPENDENCY_EDIT_LOCK, acquire_locks, agent_lock_key
from framework.services.scope_lifecycle import validate_scope_writes_in_session
from framework.skills.history import archive_skill_definition
from framework.skills.validation import validate_skill_frontmatter
from framework.utils.db_session import session_scope, write_scope

logger = get_logger()

_DB_ARTIFACT_COLUMNS = (
    "id::text, name, description, body, label, icon, default_status, "
    "in_progress_status, actions, requires_review, review_resolves_on, "
    "supports_streaming, display_mode, summarizer_name, render_spec, example_content, mdx_source, example_data, "
    "available, is_active, "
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


def _json_object_config(value: dict[str, Any] | None, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be an object")
    return value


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
            "is_active",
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
            "is_active",
            "revision",
        }
    ),
}


# Upsert the code-declared guardrails and move untouched agent instances to the new defaults; see upsert_db_guardrails.
_UPSERT_GUARDRAILS_SQL = """
                        WITH previous AS (
                            SELECT id, default_policy, default_model, default_config, default_replacement_message,
                                   default_cadence, default_check_every_n_messages, default_on_violation
                            FROM guardrails
                            WHERE id IN (
                                SELECT CAST(entry->>'id' AS uuid)
                                FROM jsonb_array_elements(CAST(:rows AS jsonb)) AS entry
                            )
                        ),
                        upserted AS (
                        INSERT INTO guardrails (
                            id, slug, label, description, stage, execution_mode, evaluator_type,
                            policy, model, config, replacement_message, cadence, check_every_n_messages, on_violation,
                            available, customized,
                            default_policy, default_model, default_config, default_replacement_message,
                            default_cadence, default_check_every_n_messages, default_on_violation,
                            is_active
                        )
                        SELECT
                            s.id, s.slug, s.label, s.description, s.stage, s.execution_mode, s.evaluator_type,
                            s.default_policy, s.default_model, s.default_config, s.default_replacement_message,
                            s.default_cadence, s.default_check_every_n_messages, s.default_on_violation,
                            true, false,
                            s.default_policy, s.default_model, s.default_config, s.default_replacement_message,
                            s.default_cadence, s.default_check_every_n_messages, s.default_on_violation,
                            true
                        FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS s(
                            id uuid, slug text, label text, description text, stage text, execution_mode text,
                            evaluator_type text, default_policy text, default_model text, default_config jsonb,
                            default_replacement_message text, default_cadence text,
                            default_check_every_n_messages integer, default_on_violation text
                        )
                        ON CONFLICT (id) DO UPDATE SET
                            slug = EXCLUDED.slug,
                            label = EXCLUDED.label,
                            description = EXCLUDED.description,
                            stage = EXCLUDED.stage,
                            execution_mode = EXCLUDED.execution_mode,
                            evaluator_type = EXCLUDED.evaluator_type,
                            default_policy = EXCLUDED.default_policy,
                            default_model = EXCLUDED.default_model,
                            default_config = EXCLUDED.default_config,
                            default_replacement_message = EXCLUDED.default_replacement_message,
                            default_cadence = EXCLUDED.default_cadence,
                            default_check_every_n_messages = EXCLUDED.default_check_every_n_messages,
                            default_on_violation = EXCLUDED.default_on_violation,
                            policy = CASE WHEN guardrails.customized
                                THEN guardrails.policy ELSE EXCLUDED.default_policy END,
                            model = CASE WHEN guardrails.customized
                                THEN guardrails.model ELSE EXCLUDED.default_model END,
                            config = CASE WHEN guardrails.customized
                                THEN guardrails.config ELSE EXCLUDED.default_config END,
                            replacement_message = CASE WHEN guardrails.customized
                                THEN guardrails.replacement_message ELSE EXCLUDED.default_replacement_message END,
                            cadence = CASE WHEN guardrails.customized
                                THEN guardrails.cadence ELSE EXCLUDED.default_cadence END,
                            check_every_n_messages = CASE WHEN guardrails.customized
                                THEN guardrails.check_every_n_messages ELSE EXCLUDED.default_check_every_n_messages END,
                            on_violation = CASE WHEN guardrails.customized
                                THEN guardrails.on_violation ELSE EXCLUDED.default_on_violation END,
                            is_active = true,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE (guardrails.slug, guardrails.label, guardrails.description,
                               guardrails.stage, guardrails.execution_mode, guardrails.evaluator_type,
                               guardrails.default_policy, guardrails.default_model,
                               guardrails.default_config, guardrails.default_replacement_message,
                               guardrails.default_cadence, guardrails.default_check_every_n_messages,
                               guardrails.default_on_violation, guardrails.is_active)
                            IS DISTINCT FROM
                              (EXCLUDED.slug, EXCLUDED.label, EXCLUDED.description,
                               EXCLUDED.stage, EXCLUDED.execution_mode, EXCLUDED.evaluator_type,
                               EXCLUDED.default_policy, EXCLUDED.default_model,
                               EXCLUDED.default_config, EXCLUDED.default_replacement_message,
                               EXCLUDED.default_cadence, EXCLUDED.default_check_every_n_messages,
                               EXCLUDED.default_on_violation, true)
                           OR (NOT guardrails.customized AND
                               (guardrails.policy, guardrails.model, guardrails.config,
                                guardrails.replacement_message, guardrails.cadence,
                                guardrails.check_every_n_messages, guardrails.on_violation)
                               IS DISTINCT FROM
                               (EXCLUDED.default_policy, EXCLUDED.default_model, EXCLUDED.default_config,
                                EXCLUDED.default_replacement_message, EXCLUDED.default_cadence,
                                EXCLUDED.default_check_every_n_messages, EXCLUDED.default_on_violation))
                        RETURNING id, default_policy, default_model, default_config, default_replacement_message,
                                  default_cadence, default_check_every_n_messages, default_on_violation
                        )
                        UPDATE agent_guardrails AS instance
                        SET policy = upserted.default_policy,
                            model = upserted.default_model,
                            config = upserted.default_config,
                            replacement_message = upserted.default_replacement_message,
                            cadence = upserted.default_cadence,
                            check_every_n_messages = upserted.default_check_every_n_messages,
                            on_violation = upserted.default_on_violation,
                            updated_at = CURRENT_TIMESTAMP
                        FROM previous JOIN upserted ON upserted.id = previous.id
                        WHERE instance.guardrail_id = previous.id
                          AND instance.is_active
                          AND (instance.policy, instance.model, instance.config, instance.replacement_message,
                               instance.cadence, instance.check_every_n_messages, instance.on_violation)
                              IS NOT DISTINCT FROM
                              (previous.default_policy, previous.default_model, previous.default_config,
                               previous.default_replacement_message, previous.default_cadence,
                               previous.default_check_every_n_messages, previous.default_on_violation)
                          AND (previous.default_policy, previous.default_model, previous.default_config,
                               previous.default_replacement_message, previous.default_cadence,
                               previous.default_check_every_n_messages, previous.default_on_violation)
                              IS DISTINCT FROM
                              (upserted.default_policy, upserted.default_model, upserted.default_config,
                               upserted.default_replacement_message, upserted.default_cadence,
                               upserted.default_check_every_n_messages, upserted.default_on_violation)
                        """


def _guardrail_catalog_row(definition: GuardrailDefinition, default_model: str | None) -> dict[str, Any]:
    """One ``jsonb_to_recordset`` entry for the guardrail catalog upsert."""
    return {
        "id": definition.id,
        "slug": definition.slug,
        "label": definition.label,
        "description": definition.description,
        "stage": definition.stage,
        "execution_mode": definition.execution_mode,
        "evaluator_type": definition.evaluator_type,
        "default_policy": definition.default_policy,
        "default_model": default_model,
        "default_config": definition.default_config,
        "default_replacement_message": definition.default_replacement_message,
        "default_cadence": definition.cadence,
        "default_check_every_n_messages": definition.default_check_every_n_messages,
        "default_on_violation": definition.default_on_violation,
    }


class _ContentCatalogMixin(ContentCatalogHost):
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
    ) -> dict[str, Any] | None:
        try:
            async with write_scope(self, session) as session:
                await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
                result = await session.execute(
                    text(
                        "WITH target AS ("
                        "  SELECT id, name, available, owner_provider, owner_scope_type, owner_scope_id "
                        "  FROM knowledge_bases "
                        "  WHERE id = CAST(:id AS uuid) AND (is_active = true OR source_index_empty = true) "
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
                                    "AND r.is_active = true ORDER BY r.agent_id"
                                ),
                                {"id": knowledge_base_id},
                            )
                        ).scalars()
                    )
                    await sync_agent_tool_requirements(self, agent_ids=agent_ids, session=session)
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

    async def _delete_by_id(self, model: type, row_id: str, label: str, *, session: AsyncSession | None = None) -> bool:
        """Delete a row by primary key. Returns True if a row was deleted."""
        try:
            async with write_scope(self, session) as session:
                row = await session.get(model, row_id)
                if not row:
                    return False
                await session.delete(row)
                return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete {label} {row_id}")
            raise

    async def _upsert_catalog_row(
        self,
        session: AsyncSession,
        *,
        table: str,
        row_id: str,
        fields: dict[str, Any],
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
    ) -> dict[str, Any]:
        """Idempotent upsert of a skill row + its support files, assigned to ``agent_ids`` in the same transaction.

        Used by both bootstrap (framework defaults) and tenant CRUD. ``creation_scope_path`` is the selected scope
        path; ``catalog_owner_path`` decides whether it owns the skill. Raises ``AgentsNotFoundError`` (and writes
        nothing) when any of ``agent_ids`` is not an active agent.
        """
        owner_path = catalog_owner_path(creation_scope_path)
        owns_session = session is None
        try:
            async with session_scope(self, session) as session:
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
                        "is_active": True,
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
                            "is_active",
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
                    from framework.services.scoped_resource_binding_service import (  # noqa: PLC0415  # LAYER-1: services.scoped_resource_binding_service imports framework.database back (cycle)
                        upsert_scoped_resource_binding_in_session,
                    )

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
                    await self.assign_skill_to_agents(agent_ids, id, session=session)
                await sync_agents_for_tool_skill(self, name, session=session)
                if owns_session:
                    await session.commit()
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
    ) -> dict[str, Any] | None:
        if not (id or name):
            raise ValueError("get_db_skill requires id= or name=")
        try:
            async with session_scope(self, session) as session:
                availability_filter = "" if include_unavailable else " AND available = true"
                if id:
                    result = await session.execute(
                        text(
                            "SELECT id::text, name, description, body, tags, required_tools, required_artifacts, "
                            "required_skills, available, "
                            "created_by_user_id, is_system_skill, created_at, updated_at, revision, frontmatter "
                            "FROM skills WHERE id = CAST(:id AS uuid) AND is_active = true" + availability_filter
                        ),
                        {"id": id},
                    )
                else:
                    result = await session.execute(
                        text(
                            "SELECT id::text, name, description, body, tags, required_tools, required_artifacts, "
                            "required_skills, available, "
                            "created_by_user_id, is_system_skill, created_at, updated_at, revision, frontmatter "
                            "FROM skills WHERE name = :name AND is_active = true" + availability_filter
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
    ) -> dict[str, Any]:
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

    async def lock_active_agents_in_session(self, session: AsyncSession, agent_ids: Sequence[str]) -> None:
        """Share-lock ``agent_ids`` for a new assignment, or raise ``AgentsNotFoundError`` naming the missing ones."""
        active = set(
            (
                await session.execute(
                    text("SELECT id FROM agents WHERE id = ANY(CAST(:ids AS text[])) AND is_active = true FOR SHARE"),
                    {"ids": list(agent_ids)},
                )
            ).scalars()
        )
        missing = tuple(agent_id for agent_id in agent_ids if agent_id not in active)
        if missing:
            raise AgentsNotFoundError(missing)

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
    ) -> dict[str, Any] | None:
        """Apply the given changes in one transaction; ``None`` when the skill is gone or the revision moved."""
        sets: list[str] = []
        params: dict[str, Any] = {"id": skill_id}
        where_parts = ["id = CAST(:id AS uuid)", "is_active = true"]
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

        owns_session = session is None
        try:
            async with session_scope(self, session) as session:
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
                        "WHERE id = CAST(:id AS uuid) AND is_active = true FOR UPDATE"
                    ),
                    {"id": skill_id},
                )
                current = lock.first()
                if current is None or (expected_revision is not None and current.revision != expected_revision):
                    if owns_session:
                        await session.rollback()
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
                    await sync_agents_for_tool_skill(self, current.name, session=session)
                if available is not None:
                    await sync_agent_tool_requirements(self, agent_ids=consumer_agent_ids, session=session)
                if owns_session:
                    await session.commit()
                return await self.get_db_skill(id=skill_id, include_unavailable=True, session=session)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update skill {skill_id!r}")
            raise

    async def delete_db_skill(self, skill_id: str, *, session: AsyncSession | None = None) -> bool:
        owns_session = session is None
        try:
            async with session_scope(self, session) as session:
                await guard_owned_catalog_write(session, "skill", skill_id)
                await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
                agent_ids = await self._lock_catalog_resource_agents_in_session(session, "skill", skill_id)
                result = await session.execute(
                    text(
                        "UPDATE skills SET is_active = false, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = CAST(:id AS uuid)"
                    ),
                    {"id": skill_id},
                )
                await sync_agent_tool_requirements(self, agent_ids=agent_ids, session=session)
                if owns_session:
                    await session.commit()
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
        example_data: dict[str, Any] | None = None,
        created_by_user_id: str | None = None,
        available: bool = True,
        owner_scope: ScopeRef | None = None,
        agent_ids: Sequence[str] = (),
        session: AsyncSession | None = None,
    ) -> dict[str, Any]:
        """Idempotent upsert of an artifact catalog row, assigned to ``agent_ids`` in the same transaction."""
        owns_session = session is None
        try:
            async with session_scope(self, session) as session:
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
                    "is_active": True,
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
                            "is_active",
                        }
                    ),
                )
                await sync_agent_tool_requirements(self, agent_ids=bound_agent_ids, session=session)
                if agent_ids:
                    await self.lock_active_agents_in_session(session, agent_ids)
                    for agent_id in agent_ids:
                        await self.assign_artifact(agent_id, id, session=session)
                if owns_session:
                    await session.commit()
                artifact = await self.get_db_artifact(id=id, include_unavailable=True, session=session)
            if artifact is None:
                raise RuntimeError(f"Upserted artifact {id!r} not found")
            return artifact
        except SQLAlchemyError as e:
            e.add_note(f"Failed to upsert artifact {id!r}")
            raise

    _GUARDRAIL_COLUMNS = (
        "id::text AS id, slug, label, description, stage, execution_mode, evaluator_type, policy, model, config, "
        "replacement_message, cadence, check_every_n_messages, on_violation, available, customized, "
        "default_policy, default_model, default_config, default_replacement_message, default_cadence, "
        "default_check_every_n_messages, default_on_violation, "
        "created_by_user_id, updated_by_user_id, created_at, updated_at"
    )

    async def upsert_db_guardrails(
        self,
        definitions: Sequence[tuple[GuardrailDefinition, str | None]],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Converge the code-declared guardrails into the catalog in one statement.

        Each entry is a definition with the default model resolved for this tenant. New rows start with effective
        values equal to the shipped defaults. On conflict the code-owned metadata and defaults are refreshed, and the
        effective values follow the new defaults until the tenant customizes the guardrail. ``available`` is
        tenant-owned and never changes here.

        An agent instance whose settings equal the previous shipped defaults (not customized) moves to the new
        defaults in the same statement, so a re-resolved default model or a changed built-in default reaches every
        agent holding the untouched guardrail. Customized instances, and tenant edits to the catalog row, never
        rewrite an instance.
        """
        if not definitions:
            return
        rows = [_guardrail_catalog_row(definition, default_model) for definition, default_model in definitions]
        try:
            async with write_scope(self, session) as session:
                await session.execute(
                    text(_UPSERT_GUARDRAILS_SQL),
                    {"rows": json.dumps(rows)},
                )
        except SQLAlchemyError as e:
            e.add_note("Failed to upsert guardrail catalog")
            raise

    async def get_db_guardrail(
        self, slug: str, *, session: AsyncSession | None = None, for_update: bool = False
    ) -> dict[str, Any] | None:
        """The active catalog row for ``slug``, or ``None``; ``for_update`` locks it in the caller's transaction."""
        lock = " FOR UPDATE" if for_update else ""
        try:
            async with session_scope(self, session) as scoped_session:
                result = await scoped_session.execute(
                    text(
                        f"SELECT {self._GUARDRAIL_COLUMNS} FROM guardrails "  # noqa: S608  # QRY-5[literal-fragment]: _GUARDRAIL_COLUMNS constant and a literal lock clause
                        f"WHERE slug = :slug AND is_active = true{lock}"
                    ),
                    {"slug": slug},
                )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get guardrail {slug!r}")
            raise

    async def list_active_db_guardrails(self, *, session: AsyncSession | None = None) -> list[dict[str, Any]]:
        """Active guardrail rows, available or not (archived rows excluded), for tenant settings reads."""
        try:
            async with session_scope(self, session) as scoped_session:
                result = await scoped_session.execute(
                    text(f"SELECT {self._GUARDRAIL_COLUMNS} FROM guardrails WHERE is_active = true ORDER BY slug")  # noqa: S608  # QRY-5[module-constant]: _GUARDRAIL_COLUMNS class constant
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            e.add_note("Failed to list active guardrails")
            raise

    async def insert_db_guardrail_in_session(
        self,
        session: AsyncSession,
        *,
        slug: str,
        label: str,
        description: str,
        stage: str,
        execution_mode: str,
        policy: str,
        model: str,
        replacement_message: str,
        cadence: str,
        check_every_n_messages: int,
        on_violation: str,
        created_by: str,
    ) -> dict[str, Any]:
        """Insert a tenant-authored LLM guardrail whose shipped defaults are its initial settings."""
        result = await session.execute(
            text(
                f"""
                INSERT INTO guardrails (
                    id, slug, label, description, stage, execution_mode, evaluator_type, policy, model,
                    replacement_message, cadence, check_every_n_messages, on_violation,
                    default_policy, default_model, default_replacement_message, default_cadence,
                    default_check_every_n_messages, default_on_violation,
                    created_by_user_id, updated_by_user_id, is_active
                ) VALUES (
                    gen_random_uuid(), :slug, :label, :description, :stage, :execution_mode, 'llm', :policy, :model,
                    :replacement_message, :cadence, :check_every_n_messages, :on_violation,
                    :policy, :model, :replacement_message, :cadence, :check_every_n_messages, :on_violation,
                    :created_by, :created_by, true
                )
                RETURNING {self._GUARDRAIL_COLUMNS}
                """  # noqa: S608  # QRY-5[module-constant]: _GUARDRAIL_COLUMNS class constant
            ),
            {
                "slug": slug,
                "label": label,
                "description": description,
                "stage": stage,
                "execution_mode": execution_mode,
                "policy": policy,
                "model": model,
                "replacement_message": replacement_message,
                "cadence": cadence,
                "check_every_n_messages": check_every_n_messages,
                "on_violation": on_violation,
                "created_by": created_by,
            },
        )
        return dict(result.mappings().one())

    async def update_db_guardrail_settings_in_session(
        self,
        session: AsyncSession,
        slug: str,
        *,
        policy: str | None,
        model: str | None,
        replacement_message: str,
        config: dict[str, object],
        cadence: str,
        check_every_n_messages: int,
        on_violation: str,
        available: bool,
        updated_by: str,
    ) -> dict[str, Any] | None:
        """Write the tenant settings of one active catalog row; ``None`` when no such row exists.

        ``customized`` is computed in the statement against the row's own ``default_*`` columns, so a submission equal
        to them returns the guardrail to its default state whatever the in-process definitions say.
        """
        result = await session.execute(
            text(
                f"""
                UPDATE guardrails
                SET
                    policy = CAST(:policy AS text),
                    model = CAST(:model AS text),
                    replacement_message = CAST(:replacement_message AS text),
                    config = CAST(:config AS jsonb),
                    cadence = CAST(:cadence AS text),
                    check_every_n_messages = :check_every_n_messages,
                    on_violation = CAST(:on_violation AS text),
                    available = :available,
                    customized = (
                        CAST(:policy AS text) IS DISTINCT FROM default_policy
                        OR CAST(:model AS text) IS DISTINCT FROM default_model
                        OR CAST(:replacement_message AS text) IS DISTINCT FROM default_replacement_message
                        OR CAST(:config AS jsonb) IS DISTINCT FROM default_config
                        OR CAST(:cadence AS text) IS DISTINCT FROM default_cadence
                        OR :check_every_n_messages <> default_check_every_n_messages
                        OR CAST(:on_violation AS text) <> default_on_violation
                    ),
                    updated_by_user_id = :updated_by,
                    updated_at = CURRENT_TIMESTAMP
                WHERE slug = :slug AND is_active = true
                RETURNING {self._GUARDRAIL_COLUMNS}
                """  # noqa: S608  # QRY-5[module-constant]: _GUARDRAIL_COLUMNS class constant
            ),
            {
                "policy": policy,
                "model": model,
                "replacement_message": replacement_message,
                "config": json.dumps(config),
                "cadence": cadence,
                "check_every_n_messages": check_every_n_messages,
                "on_violation": on_violation,
                "available": available,
                "updated_by": updated_by,
                "slug": slug,
            },
        )
        row = result.fetchone()
        return dict(row._mapping) if row else None

    async def archive_db_guardrail_in_session(self, session: AsyncSession, slug: str, *, archived_by: str) -> int:
        """Archive one active catalog row and deactivate every agent instance of it; return the instances deactivated.

        Saved run metadata keeps the slug, so past reviews still render the guardrail by id.
        """
        result = await session.execute(
            text(
                """
                WITH archived AS (
                    UPDATE guardrails
                    SET is_active = false, updated_by_user_id = :archived_by, updated_at = CURRENT_TIMESTAMP
                    WHERE slug = :slug AND is_active = true
                    RETURNING id
                )
                UPDATE agent_guardrails AS instance
                SET is_active = false, updated_by_user_id = :archived_by, updated_at = CURRENT_TIMESTAMP
                FROM archived
                WHERE instance.guardrail_id = archived.id AND instance.is_active = true
                """
            ),
            {"slug": slug, "archived_by": archived_by},
        )
        return cast(CursorResult[Any], result).rowcount  # stubs type DML execute() as Result

    async def get_db_artifact(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        include_unavailable: bool = False,
        include_archived: bool = False,
        session: AsyncSession | None = None,
    ) -> dict[str, Any] | None:
        if not (id or name):
            raise ValueError("get_db_artifact requires id= or name=")
        try:
            async with session_scope(self, session) as session:
                availability_filter = "" if include_unavailable else " AND available = true"
                active_filter = "" if include_archived else " AND is_active = true"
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
                            + " ORDER BY is_active DESC, updated_at DESC LIMIT 1"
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
        example_data: dict[str, Any] | None = None,
        created_by_user_id: str | None,
        available: bool,
        owner_scope: ScopeRef | None = None,
        agent_ids: Sequence[str] = (),
        session: AsyncSession | None = None,
    ) -> dict[str, Any]:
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
        example_data: dict[str, Any] | None = None,
        available: bool | None = None,
        expected_revision: int | None = None,
        actor_user_id: str | None = None,
        clear_summarizer_name: bool = False,
    ) -> dict[str, Any] | None:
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
                        "WHERE id=CAST(:id AS uuid) AND is_active=true FOR UPDATE"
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
        params: dict[str, Any] = {"id": artifact_id}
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
                "WHERE id = CAST(:id AS uuid) AND is_active = true "
                f"RETURNING {_DB_ARTIFACT_COLUMNS}"
            ),
            params,
        )
        row = result.mappings().first()
        if row is not None and available is not None:
            await sync_agent_tool_requirements(self, agent_ids=consumer_agent_ids, session=session)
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
                SET is_active = false,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = CAST(:id AS uuid)
                    AND is_active = true
                RETURNING id;
                """
            ),
            {"id": artifact_id},
        )
        archived = result.first() is not None
        if archived:
            await sync_agent_tool_requirements(self, agent_ids=agent_ids, session=session)
        return archived

    async def get_db_mention_type_availability(
        self, mention_type_key: str, *, session: AsyncSession | None = None
    ) -> bool | None:
        try:
            async with session_scope(self, session) as scoped:
                result = await scoped.execute(
                    text("SELECT available FROM mention_type_availability WHERE mention_type_key = :mention_type_key"),
                    {"mention_type_key": mention_type_key},
                )
                return result.scalar_one_or_none()
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get mention type availability for {mention_type_key!r}")
            raise

    async def list_db_mention_type_availability(self, *, session: AsyncSession | None = None) -> dict[str, bool]:
        try:
            async with session_scope(self, session) as scoped_session:
                result = await scoped_session.execute(
                    text("SELECT mention_type_key, available FROM mention_type_availability")
                )
                return {row.mention_type_key: row.available for row in result.fetchall()}
        except SQLAlchemyError as e:
            e.add_note("Failed to list mention type availability")
            raise

    async def set_db_mention_type_available(
        self, mention_type_key: str, available: bool, *, session: AsyncSession | None = None
    ) -> None:
        try:
            async with write_scope(self, session) as session:
                await session.execute(
                    text(
                        """
                        INSERT INTO mention_type_availability (mention_type_key, available)
                        VALUES (:mention_type_key, :available)
                        ON CONFLICT (mention_type_key) DO UPDATE
                        SET available = EXCLUDED.available
                        """
                    ),
                    {"mention_type_key": mention_type_key, "available": available},
                )
        except SQLAlchemyError as e:
            e.add_note(f"Failed to set mention type {mention_type_key!r} available={available}")
            raise

    async def create_db_mention_type(
        self,
        *,
        key: str,
        label: str,
        description: str = "",
        trigger: str = "@",
        icon: str = "keyword-tag",
        icon_color: str = "gray",
        provider_key: str = "static",
        source_config: dict[str, Any] | None = None,
        display_config: dict[str, Any] | None = None,
        drawer_config: dict[str, Any] | None = None,
        hover_config: dict[str, Any] | None = None,
        enrichment_config: dict[str, Any] | None = None,
        created_by_user_id: str | None,
        agent_ids: Sequence[str],
        session: AsyncSession | None = None,
    ) -> dict[str, Any]:
        """Insert a mention type and assign it to ``agent_ids`` in one transaction.

        Raises ``AgentsNotFoundError`` (writing nothing) when any agent is missing or inactive.
        """
        mention_type_id = str(uuid.uuid4())
        params = {
            "id": mention_type_id,
            "key": key,
            "label": label,
            "description": description,
            "trigger": trigger,
            "icon": icon,
            "icon_color": icon_color,
            "provider_key": provider_key,
            "source_config": json.dumps(_json_object_config(source_config, "source_config")),
            "display_config": json.dumps(_json_object_config(display_config, "display_config")),
            "drawer_config": json.dumps(_json_object_config(drawer_config, "drawer_config")),
            "hover_config": json.dumps(_json_object_config(hover_config, "hover_config")),
            "enrichment_config": json.dumps(_json_object_config(enrichment_config, "enrichment_config")),
            "created_by_user_id": created_by_user_id,
        }
        try:
            async with write_scope(self, session) as session:
                result = await session.execute(
                    text(
                        """
                        INSERT INTO mention_types (
                            id, key, label, description, trigger, icon, icon_color, provider_key,
                            source_config, display_config, drawer_config, hover_config, enrichment_config,
                            created_by_user_id
                        ) VALUES (
                            CAST(:id AS uuid), :key, :label, :description, :trigger, :icon, :icon_color, :provider_key,
                            CAST(:source_config AS jsonb), CAST(:display_config AS jsonb),
                            CAST(:drawer_config AS jsonb),
                            CAST(:hover_config AS jsonb), CAST(:enrichment_config AS jsonb), :created_by_user_id
                        )
                        RETURNING id::text, key, label, description, trigger, icon, icon_color, provider_key,
                            source_config, display_config, drawer_config, hover_config, enrichment_config,
                            created_by_user_id, created_at, updated_at
                        """
                    ),
                    params,
                )
                row = result.one()
                missing = [
                    agent_id
                    for agent_id in agent_ids
                    if not await self._update_agent_mention_selection_in_session(
                        session, agent_id, lambda selection: selection_with(selection, key)
                    )
                ]
                if missing:
                    raise AgentsNotFoundError(tuple(missing))
                return dict(row._mapping)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to create mention type {mention_type_id!r}")
            raise

    async def get_db_mention_type(
        self, *, id: str | None = None, key: str | None = None, session: AsyncSession | None = None
    ) -> dict[str, Any] | None:
        if not (id or key):
            raise ValueError("get_db_mention_type requires id= or key=")
        cols = (
            "id::text, key, label, description, trigger, icon, icon_color, provider_key, "
            "source_config, display_config, drawer_config, hover_config, enrichment_config, "
            "created_by_user_id, created_at, updated_at"
        )
        try:
            async with session_scope(self, session) as scoped:
                if id:
                    result = await scoped.execute(
                        text(f"SELECT {cols} FROM mention_types WHERE id = CAST(:id AS uuid) AND is_active = true"),  # noqa: S608  # QRY-5[literal-fragment]: cols is the fixed mention_types column string above
                        {"id": id},
                    )
                else:
                    result = await scoped.execute(
                        text(f"SELECT {cols} FROM mention_types WHERE key = :key AND is_active = true"),  # noqa: S608  # QRY-5[literal-fragment]: cols is the fixed mention_types column string above
                        {"key": key},
                    )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get mention type (id={id!r}, key={key!r})")
            raise

    async def list_db_mention_types(self, *, session: AsyncSession | None = None) -> list[dict[str, Any]]:
        cols = (
            "id::text, key, label, description, trigger, icon, icon_color, provider_key, "
            "source_config, display_config, drawer_config, hover_config, enrichment_config, "
            "created_by_user_id, created_at, updated_at"
        )
        try:
            async with session_scope(self, session) as scoped_session:
                result = await scoped_session.execute(
                    text(f"SELECT {cols} FROM mention_types WHERE is_active = true ORDER BY key")  # noqa: S608  # QRY-5[literal-fragment]: cols is the fixed mention_types column string above
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            e.add_note("Failed to list mention types")
            raise

    async def update_db_mention_type(
        self,
        mention_type_id: str,
        *,
        label: str | None = None,
        description: str | None = None,
        trigger: str | None = None,
        icon: str | None = None,
        icon_color: str | None = None,
        provider_key: str | None = None,
        source_config: dict[str, Any] | None = None,
        display_config: dict[str, Any] | None = None,
        drawer_config: dict[str, Any] | None = None,
        hover_config: dict[str, Any] | None = None,
        enrichment_config: dict[str, Any] | None = None,
        session: AsyncSession | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: dict[str, Any] = {"id": mention_type_id}
        for column, value in (
            ("label", label),
            ("description", description),
            ("trigger", trigger),
            ("icon", icon),
            ("icon_color", icon_color),
            ("provider_key", provider_key),
        ):
            if value is not None:
                sets.append(f"{column} = :{column}")
                params[column] = value
        for column, value in (
            ("source_config", source_config),
            ("display_config", display_config),
            ("drawer_config", drawer_config),
            ("hover_config", hover_config),
            ("enrichment_config", enrichment_config),
        ):
            if value is not None:
                sets.append(f"{column} = CAST(:{column} AS jsonb)")
                params[column] = json.dumps(value)
        if not sets:
            return await self.get_db_mention_type(id=mention_type_id, session=session)
        sets.append("updated_at = CURRENT_TIMESTAMP")

        try:
            async with write_scope(self, session) as scoped_session:
                await scoped_session.execute(
                    text(
                        f"UPDATE mention_types SET {', '.join(sets)} WHERE id = CAST(:id AS uuid) AND is_active = true"  # noqa: S608  # QRY-5[literal-fragment]: SET columns come from literal tuples; values are bind params
                    ),
                    params,
                )
            return await self.get_db_mention_type(id=mention_type_id, session=session)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update mention type {mention_type_id!r}")
            raise

    async def list_agent_mention_type_selections(
        self, *, agent_id: str | None = None, session: AsyncSession | None = None
    ) -> list[tuple[AgentRef, list[str] | None]]:
        """Each active agent (or only ``agent_id``) with its stored mention type selection."""
        try:
            async with session_scope(self, session) as scoped_session:
                result = await scoped_session.execute(
                    text(
                        """
                        SELECT id::text, name, extra_metadata
                        FROM agents
                        WHERE is_active = true
                          AND (CAST(:agent_id AS text) IS NULL OR id = :agent_id)
                        ORDER BY lower(name), id
                        """
                    ),
                    {"agent_id": agent_id},
                )
                return [
                    (AgentRef(id=row.id, name=row.name), mention_type_keys_from_metadata(row.extra_metadata))
                    for row in result.fetchall()
                ]
        except SQLAlchemyError as e:
            e.add_note("Failed to list agent mention type selections")
            raise

    async def update_agent_mention_type_selection(
        self,
        agent_id: str,
        update: Callable[[list[str] | None], list[str] | None],
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Apply ``update`` to the agent's mention type selection under a row lock; ``False`` if it is not active."""
        try:
            async with write_scope(self, session) as session:
                return await self._update_agent_mention_selection_in_session(session, agent_id, update)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update mention type selection for agent {agent_id!r}")
            raise

    async def _update_agent_mention_selection_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        update: Callable[[list[str] | None], list[str] | None],
    ) -> bool:
        result = await session.execute(
            text("SELECT extra_metadata FROM agents WHERE id = :agent_id AND is_active = true FOR UPDATE"),
            {"agent_id": agent_id},
        )
        row = result.first()
        if row is None:
            return False
        metadata = dict(row.extra_metadata or {})
        current = mention_type_keys_from_metadata(metadata)
        selection = update(current)
        if selection == current:
            return True
        if selection is None:
            metadata.pop(AGENT_MENTION_TYPE_KEYS_METADATA_KEY, None)
        else:
            metadata[AGENT_MENTION_TYPE_KEYS_METADATA_KEY] = selection
        await session.execute(
            text(
                """
                UPDATE agents
                SET extra_metadata = CAST(:metadata AS json), updated_at = CURRENT_TIMESTAMP
                WHERE id = :agent_id
                """
            ),
            {"agent_id": agent_id, "metadata": json.dumps(metadata)},
        )
        return True

    async def delete_db_mention_type(self, mention_type_id: str, *, session: AsyncSession | None = None) -> bool:
        try:
            async with write_scope(self, session) as session:
                result = await session.execute(
                    text(
                        """
                        UPDATE mention_types
                        SET is_active = false,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = CAST(:id AS uuid)
                          AND is_active = true
                        RETURNING key
                        """
                    ),
                    {"id": mention_type_id},
                )
                mention_type_key = result.scalar_one_or_none()
                if mention_type_key is not None:
                    await session.execute(
                        text("DELETE FROM mention_type_availability WHERE mention_type_key = :mention_type_key"),
                        {"mention_type_key": mention_type_key},
                    )
                    await session.execute(
                        text(
                            """
                            UPDATE agents
                            SET extra_metadata = jsonb_set(
                                    extra_metadata::jsonb,
                                    '{mention_type_keys}',
                                    (extra_metadata::jsonb -> 'mention_type_keys') - :mention_type_key
                                )::json,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE jsonb_typeof(extra_metadata::jsonb -> 'mention_type_keys') = 'array'
                              AND (extra_metadata::jsonb -> 'mention_type_keys') ? :mention_type_key
                            """
                        ),
                        {"mention_type_key": mention_type_key},
                    )
                return mention_type_key is not None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete mention type {mention_type_id!r}")
            raise
