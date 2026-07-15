# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

from collections.abc import Sequence
import json
from typing import Any
import uuid

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def _json_object_config(value: dict[str, Any] | None, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be an object")
    return value


class _ContentCatalogMixin:
    async def _delete_by_id(self, model: type, row_id: str, label: str) -> bool:
        """Delete a row by primary key. Returns True if a row was deleted."""
        try:
            async with self.async_session_factory() as session:
                row = await session.get(model, row_id)
                if not row:
                    return False
                await session.delete(row)
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete {label} {row_id}: {e}")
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
                f"INSERT INTO {table} ({', '.join(columns)}) "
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
        required_any_tools: list[str] | None = None,
        files: dict[str, str] | None = None,
        created_by_user_id: str | None = None,
        is_system_skill: bool = False,
    ) -> dict[str, Any]:
        """Idempotent upsert of a skill row + its support files.

        Used by both bootstrap (framework defaults) and tenant CRUD.
        """
        try:
            async with self.async_session_factory() as session:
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
                        "required_any_tools": json.dumps(list(required_any_tools or [])),
                        "created_by_user_id": created_by_user_id,
                        "is_system_skill": is_system_skill,
                        "enabled": True,
                        "is_active": True,
                    },
                    jsonb_fields=frozenset({"tags", "required_tools", "required_any_tools"}),
                    update_fields=frozenset(
                        {
                            "name",
                            "description",
                            "body",
                            "tags",
                            "required_tools",
                            "required_any_tools",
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
                    for path, content in files.items():
                        await session.execute(
                            text(
                                "INSERT INTO skill_files (skill_id, path, content) "
                                "VALUES (CAST(:id AS uuid), :path, :content)"
                            ),
                            {"id": id, "path": path, "content": content},
                        )

                await session.commit()
            return await self.get_db_skill(id=id, include_disabled=True) or {}
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert skill {id!r}: {e}")
            raise

    async def get_db_skill(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        include_disabled: bool = False,
    ) -> dict[str, Any] | None:
        if not (id or name):
            raise ValueError("get_db_skill requires id= or name=")
        try:
            async with self.async_session_factory() as session:
                enabled_filter = "" if include_disabled else " AND enabled = true"
                if id:
                    result = await session.execute(
                        text(
                            "SELECT id::text, name, description, body, tags, required_tools, required_any_tools, "
                            "enabled, "
                            "created_by_user_id, is_system_skill, created_at, updated_at, revision "
                            "FROM skills WHERE id = CAST(:id AS uuid) AND is_active = true" + enabled_filter
                        ),
                        {"id": id},
                    )
                else:
                    result = await session.execute(
                        text(
                            "SELECT id::text, name, description, body, tags, required_tools, required_any_tools, "
                            "enabled, "
                            "created_by_user_id, is_system_skill, created_at, updated_at, revision "
                            "FROM skills WHERE name = :name AND is_active = true" + enabled_filter
                        ),
                        {"name": name},
                    )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get skill ({id=}, {name=}): {e}")
            raise

    async def list_db_skills(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        try:
            async with self.async_session_factory() as session:
                enabled_filter = "" if include_disabled else " AND enabled = true"
                result = await session.execute(
                    text(
                        "SELECT id::text, name, description, body, tags, required_tools, required_any_tools, enabled, "
                        "created_by_user_id, is_system_skill, created_at, updated_at, revision "
                        "FROM skills WHERE is_active = true" + enabled_filter + " ORDER BY name"
                    )
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list skills: {e}")
            raise

    async def create_db_skill(
        self,
        *,
        name: str,
        description: str,
        body: str,
        tags: list[str] | None = None,
        files: dict[str, str] | None = None,
        created_by_user_id: str | None,
    ) -> dict[str, Any]:
        return await self.upsert_db_skill(
            id=str(uuid.uuid4()),
            name=name,
            description=description,
            body=body,
            tags=tags,
            files=files,
            created_by_user_id=created_by_user_id,
            is_system_skill=False,
        )

    async def update_db_skill(
        self,
        skill_id: str,
        *,
        description: str | None = None,
        body: str | None = None,
        tags: list[str] | None = None,
        upsert_files: dict[str, str] | None = None,
        delete_file_paths: list[str] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any] | None:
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

        if not sets and upsert_files is None and delete_file_paths is None:
            return await self.get_db_skill(id=skill_id, include_disabled=True)

        try:
            async with self.async_session_factory() as session:
                if expected_revision is not None:
                    lock = await session.execute(
                        text(
                            "SELECT revision FROM skills WHERE id = CAST(:id AS uuid) AND is_active = true FOR UPDATE"
                        ),
                        {"id": skill_id},
                    )
                    current = lock.first()
                    if current is None or int(current.revision) != expected_revision:
                        await session.rollback()
                        return None
                if sets:
                    sets.append("updated_at = CURRENT_TIMESTAMP")
                    sets.append("revision = revision + 1")
                    await session.execute(
                        text(f"UPDATE skills SET {', '.join(sets)} WHERE {' AND '.join(where_parts)}"),
                        params,
                    )
                files_changed = False
                if upsert_files is not None:
                    for path, content in upsert_files.items():
                        await session.execute(
                            text(
                                "INSERT INTO skill_files (skill_id, path, content) "
                                "VALUES (CAST(:id AS uuid), :path, :content) "
                                "ON CONFLICT (skill_id, path) DO UPDATE SET "
                                "content = EXCLUDED.content, updated_at = CURRENT_TIMESTAMP"
                            ),
                            {"id": skill_id, "path": path, "content": content},
                        )
                    files_changed = True
                if delete_file_paths is not None:
                    for path in delete_file_paths:
                        await session.execute(
                            text("DELETE FROM skill_files WHERE skill_id = CAST(:id AS uuid) AND path = :path"),
                            {"id": skill_id, "path": path},
                        )
                    files_changed = True
                if files_changed and not sets:
                    await session.execute(
                        text(
                            "UPDATE skills SET updated_at = CURRENT_TIMESTAMP, revision = revision + 1 "
                            f"WHERE {' AND '.join(where_parts)}"
                        ),
                        params,
                    )
                await session.commit()
        except SQLAlchemyError as e:
            logger.error(f"Failed to update skill {skill_id!r}: {e}")
            raise
        return await self.get_db_skill(id=skill_id, include_disabled=True)

    async def delete_db_skill(self, skill_id: str) -> bool:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        "UPDATE skills SET is_active = false, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = CAST(:id AS uuid)"
                    ),
                    {"id": skill_id},
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete skill {skill_id!r}: {e}")
            raise

    async def set_db_skill_available(self, skill_id: str, available: bool) -> dict[str, Any] | None:
        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(
                        "UPDATE skills SET enabled = :enabled, updated_at = CURRENT_TIMESTAMP, revision = revision + 1 "
                        "WHERE id = CAST(:id AS uuid) AND is_active = true"
                    ),
                    {"id": skill_id, "enabled": available},
                )
                await session.commit()
            return await self.get_db_skill(id=skill_id, include_disabled=True)
        except SQLAlchemyError as e:
            logger.error(f"Failed to set skill {skill_id!r} available={available}: {e}")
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
        created_by_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Idempotent upsert of an artifact catalog row."""
        try:
            async with self.async_session_factory() as session:
                await self._upsert_catalog_row(
                    session,
                    table="artifacts",
                    row_id=id,
                    fields={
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
                        "created_by_user_id": created_by_user_id,
                        "enabled": True,
                        "is_active": True,
                    },
                    jsonb_fields=frozenset({"actions", "review_resolves_on"}),
                    update_fields=frozenset(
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
                            "is_active",
                        }
                    ),
                )
                await session.commit()
            return await self.get_db_artifact(id=id, include_disabled=True) or {}
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert artifact {id!r}: {e}")
            raise

    async def get_db_artifact(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        include_disabled: bool = False,
    ) -> dict[str, Any] | None:
        if not (id or name):
            raise ValueError("get_db_artifact requires id= or name=")
        try:
            async with self.async_session_factory() as session:
                enabled_filter = "" if include_disabled else " AND enabled = true"
                cols = (
                    "id::text, name, description, body, label, icon, default_status, "
                    "in_progress_status, actions, requires_review, review_resolves_on, "
                    "supports_streaming, display_mode, summarizer_name, enabled, "
                    "created_by_user_id, created_at, updated_at"
                )
                if id:
                    result = await session.execute(
                        text(
                            f"SELECT {cols} FROM artifacts "
                            "WHERE id = CAST(:id AS uuid) AND is_active = true" + enabled_filter
                        ),
                        {"id": id},
                    )
                else:
                    result = await session.execute(
                        text(f"SELECT {cols} FROM artifacts WHERE name = :name AND is_active = true" + enabled_filter),
                        {"name": name},
                    )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get artifact ({id=}, {name=}): {e}")
            raise

    async def list_db_artifacts(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        try:
            async with self.async_session_factory() as session:
                enabled_filter = "" if include_disabled else " AND enabled = true"
                cols = (
                    "id::text, name, description, body, label, icon, default_status, "
                    "in_progress_status, actions, requires_review, review_resolves_on, "
                    "supports_streaming, display_mode, summarizer_name, enabled, "
                    "created_by_user_id, created_at, updated_at"
                )
                result = await session.execute(
                    text(f"SELECT {cols} FROM artifacts WHERE is_active = true" + enabled_filter + " ORDER BY name")
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list artifacts: {e}")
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
        created_by_user_id: str | None,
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
            created_by_user_id=created_by_user_id,
        )

    async def create_db_artifact_assigned_to_agent(
        self,
        *,
        agent_id: str,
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
        created_by_user_id: str | None,
    ) -> dict[str, Any]:
        artifact_id = str(uuid.uuid4())
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        """
                        WITH inserted_artifact AS (
                            INSERT INTO artifacts (
                                id, name, description, body, label, icon,
                                default_status, in_progress_status, actions,
                                requires_review, review_resolves_on, supports_streaming,
                                display_mode, summarizer_name, created_by_user_id, enabled, is_active
                            )
                            VALUES (
                                CAST(:id AS uuid), :name, :description, :body, :label, :icon,
                                :default_status, :in_progress_status, CAST(:actions AS jsonb),
                                :requires_review, CAST(:review_resolves_on AS jsonb), :supports_streaming,
                                :display_mode, :summarizer_name, :created_by, true, true
                            )
                            RETURNING
                                id,
                                id::text AS text_id,
                                name,
                                description,
                                body,
                                label,
                                icon,
                                default_status,
                                in_progress_status,
                                actions,
                                requires_review,
                                review_resolves_on,
                                supports_streaming,
                                display_mode,
                                summarizer_name,
                                enabled,
                                created_by_user_id,
                                created_at,
                                updated_at
                        ),
                        assigned_artifact AS (
                            INSERT INTO agent_artifacts (agent_id, artifact_id, is_active)
                            SELECT CAST(:agent_id AS uuid), id, true
                            FROM inserted_artifact
                            ON CONFLICT (agent_id, artifact_id) DO UPDATE SET
                                is_active = true,
                                updated_at = CURRENT_TIMESTAMP
                            RETURNING artifact_id
                        )
                        SELECT
                            ia.text_id AS id,
                            ia.name,
                            ia.description,
                            ia.body,
                            ia.label,
                            ia.icon,
                            ia.default_status,
                            ia.in_progress_status,
                            ia.actions,
                            ia.requires_review,
                            ia.review_resolves_on,
                            ia.supports_streaming,
                            ia.display_mode,
                            ia.summarizer_name,
                            ia.enabled,
                            ia.created_by_user_id,
                            ia.created_at,
                            ia.updated_at
                        FROM inserted_artifact ia
                        JOIN assigned_artifact aa ON aa.artifact_id = ia.id
                        """
                    ),
                    {
                        "id": artifact_id,
                        "agent_id": agent_id,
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
                        "created_by": created_by_user_id,
                    },
                )
                row = result.fetchone()
                await session.commit()
                return dict(row._mapping) if row else {}
        except SQLAlchemyError as e:
            logger.error(f"Failed to create artifact {artifact_id!r} assigned to agent {agent_id!r}: {e}")
            raise

    async def update_db_artifact(
        self,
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
    ) -> dict[str, Any] | None:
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
        if not sets:
            return await self.get_db_artifact(id=artifact_id, include_disabled=True)
        sets.append("updated_at = CURRENT_TIMESTAMP")

        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(f"UPDATE artifacts SET {', '.join(sets)} WHERE id = CAST(:id AS uuid) AND is_active = true"),
                    params,
                )
                await session.commit()
            return await self.get_db_artifact(id=artifact_id, include_disabled=True)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact {artifact_id!r}: {e}")
            raise

    async def delete_db_artifact(self, artifact_id: str) -> bool:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        """
                        WITH deleted_artifact AS (
                            UPDATE artifacts
                            SET is_active = false,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = CAST(:id AS uuid)
                                AND is_active = true
                            RETURNING id
                        ),
                        deactivated_assignments AS (
                            UPDATE agent_artifacts
                            SET is_active = false,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE artifact_id IN (SELECT id FROM deleted_artifact)
                            RETURNING artifact_id
                        )
                        SELECT
                            EXISTS(SELECT 1 FROM deleted_artifact) AS deleted,
                            (SELECT COUNT(*) FROM deactivated_assignments) AS deactivated_assignments;
                        """
                    ),
                    {"id": artifact_id},
                )
                row = result.one_or_none()
                if row is None:
                    await session.commit()
                    return False
                deleted = bool(row.deleted)
                deactivated_assignments = int(row.deactivated_assignments)
                await session.commit()
                if deleted:
                    logger.info(
                        f"Deleted artifact {artifact_id!r} and deactivated {deactivated_assignments} agent assignments",
                        event="artifact_deleted",
                        data={
                            "artifact_id": artifact_id,
                            "deactivated_assignments": deactivated_assignments,
                        },
                    )
                return deleted
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete artifact {artifact_id!r}: {e}")
            raise

    async def set_db_artifact_available(self, artifact_id: str, available: bool) -> dict[str, Any] | None:
        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(
                        "UPDATE artifacts SET enabled = :enabled, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = CAST(:id AS uuid) AND is_active = true"
                    ),
                    {"id": artifact_id, "enabled": available},
                )
                await session.commit()
            return await self.get_db_artifact(id=artifact_id, include_disabled=True)
        except SQLAlchemyError as e:
            logger.error(f"Failed to set artifact {artifact_id!r} available={available}: {e}")
            raise

    async def get_db_mention_type_availability(self, mention_type_key: str) -> bool | None:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text("SELECT enabled FROM mention_type_availability WHERE mention_type_key = :mention_type_key"),
                    {"mention_type_key": mention_type_key},
                )
                return result.scalar_one_or_none()
        except SQLAlchemyError as e:
            logger.error(f"Failed to get mention type availability for {mention_type_key!r}: {e}")
            raise

    async def list_db_mention_type_availability(self) -> dict[str, bool]:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(text("SELECT mention_type_key, enabled FROM mention_type_availability"))
                return {row.mention_type_key: row.enabled for row in result.fetchall()}
        except SQLAlchemyError as e:
            logger.error(f"Failed to list mention type availability: {e}")
            raise

    async def set_db_mention_type_enabled(self, mention_type_key: str, enabled: bool) -> None:
        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(
                        """
                        INSERT INTO mention_type_availability (mention_type_key, enabled)
                        VALUES (:mention_type_key, :enabled)
                        ON CONFLICT (mention_type_key) DO UPDATE
                        SET enabled = EXCLUDED.enabled
                        """
                    ),
                    {"mention_type_key": mention_type_key, "enabled": enabled},
                )
                await session.commit()
        except SQLAlchemyError as e:
            logger.error(f"Failed to set mention type {mention_type_key!r} enabled={enabled}: {e}")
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
    ) -> dict[str, Any]:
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
            async with self.async_session_factory() as session:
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
                await session.commit()
                return dict(row._mapping)
        except SQLAlchemyError as e:
            logger.error(f"Failed to create mention type {mention_type_id!r}: {e}")
            raise

    async def get_db_mention_type(self, *, id: str | None = None, key: str | None = None) -> dict[str, Any] | None:
        if not (id or key):
            raise ValueError("get_db_mention_type requires id= or key=")
        cols = (
            "id::text, key, label, description, trigger, icon, icon_color, provider_key, "
            "source_config, display_config, drawer_config, hover_config, enrichment_config, "
            "created_by_user_id, created_at, updated_at"
        )
        try:
            async with self.async_session_factory() as session:
                if id:
                    result = await session.execute(
                        text(f"SELECT {cols} FROM mention_types WHERE id = CAST(:id AS uuid) AND is_active = true"),
                        {"id": id},
                    )
                else:
                    result = await session.execute(
                        text(f"SELECT {cols} FROM mention_types WHERE key = :key AND is_active = true"),
                        {"key": key},
                    )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get mention type ({id=}, {key=}): {e}")
            raise

    async def list_db_mention_types(self) -> list[dict[str, Any]]:
        cols = (
            "id::text, key, label, description, trigger, icon, icon_color, provider_key, "
            "source_config, display_config, drawer_config, hover_config, enrichment_config, "
            "created_by_user_id, created_at, updated_at"
        )
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(f"SELECT {cols} FROM mention_types WHERE is_active = true ORDER BY key")
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list mention types: {e}")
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
            return await self.get_db_mention_type(id=mention_type_id)
        sets.append("updated_at = CURRENT_TIMESTAMP")

        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(
                        f"UPDATE mention_types SET {', '.join(sets)} WHERE id = CAST(:id AS uuid) AND is_active = true"
                    ),
                    params,
                )
                await session.commit()
            return await self.get_db_mention_type(id=mention_type_id)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update mention type {mention_type_id!r}: {e}")
            raise

    async def list_agent_mention_type_references(self, mention_type_key: str) -> list[dict[str, str]]:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        """
                        SELECT id::text, name
                        FROM agents
                        WHERE is_active = true
                          AND EXISTS (
                            SELECT 1
                            FROM jsonb_array_elements_text(
                              CASE
                                WHEN jsonb_typeof(extra_metadata::jsonb -> 'mention_type_keys') = 'array'
                                THEN extra_metadata::jsonb -> 'mention_type_keys'
                                ELSE '[]'::jsonb
                              END
                            ) AS mention_key(value)
                            WHERE mention_key.value = :mention_type_key
                          )
                        ORDER BY lower(name), id
                        """
                    ),
                    {"mention_type_key": mention_type_key},
                )
                return [{"id": row.id, "name": row.name} for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list agent references for mention type {mention_type_key!r}: {e}")
            raise

    async def delete_db_mention_type(self, mention_type_id: str) -> bool:
        try:
            async with self.async_session_factory() as session:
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
                await session.commit()
                return mention_type_key is not None
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete mention type {mention_type_id!r}: {e}")
            raise
