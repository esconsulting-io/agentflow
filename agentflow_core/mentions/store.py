"""Mention type storage and agent selections."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.base import AgentRef
from agentflow_core.database.errors import AgentsNotFoundError
from agentflow_core.mentions.assignments import (
    AGENT_MENTION_TYPE_KEYS_METADATA_KEY,
    mention_type_keys_from_metadata,
    selection_with,
)
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


def _json_object_config(value: dict[str, Any] | None, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be an object")
    return value


@dataclass(frozen=True, slots=True)
class MentionTypeStore:
    db: PostgreSQLSessionPool

    async def get_db_mention_type_availability(
        self, mention_type_key: str, *, session: AsyncSession | None = None
    ) -> bool | None:
        try:
            async with session_scope(self.db, session) as scoped:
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
            async with session_scope(self.db, session) as scoped_session:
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
            async with write_scope(self.db, session) as session:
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
            async with write_scope(self.db, session) as session:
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
            async with session_scope(self.db, session) as scoped:
                if id:
                    result = await scoped.execute(
                        text(f"SELECT {cols} FROM mention_types WHERE id = CAST(:id AS uuid) AND archived_at IS NULL"),  # noqa: S608  # QRY-5[literal-fragment]: cols is the fixed mention_types column string above
                        {"id": id},
                    )
                else:
                    result = await scoped.execute(
                        text(f"SELECT {cols} FROM mention_types WHERE key = :key AND archived_at IS NULL"),  # noqa: S608  # QRY-5[literal-fragment]: cols is the fixed mention_types column string above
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
            async with session_scope(self.db, session) as scoped_session:
                result = await scoped_session.execute(
                    text(f"SELECT {cols} FROM mention_types WHERE archived_at IS NULL ORDER BY key")  # noqa: S608  # QRY-5[literal-fragment]: cols is the fixed mention_types column string above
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
            async with write_scope(self.db, session) as scoped_session:
                await scoped_session.execute(
                    text(
                        f"UPDATE mention_types SET {', '.join(sets)} "  # noqa: S608  # QRY-5[literal-fragment]: SET columns come from literal tuples; values are bind params
                        "WHERE id = CAST(:id AS uuid) AND archived_at IS NULL"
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
            async with session_scope(self.db, session) as scoped_session:
                result = await scoped_session.execute(
                    text(
                        """
                        SELECT id::text, name, extra_metadata
                        FROM agents
                        WHERE archived_at IS NULL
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
            async with write_scope(self.db, session) as session:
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
            text("SELECT extra_metadata FROM agents WHERE id = :agent_id AND archived_at IS NULL FOR UPDATE"),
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
            async with write_scope(self.db, session) as session:
                result = await session.execute(
                    text(
                        """
                        UPDATE mention_types
                        SET archived_at = CURRENT_TIMESTAMP,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = CAST(:id AS uuid)
                          AND archived_at IS NULL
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
                                    extra_metadata,
                                    '{mention_type_keys}',
                                    (extra_metadata -> 'mention_type_keys') - :mention_type_key
                                ),
                                updated_at = CURRENT_TIMESTAMP
                            WHERE jsonb_typeof(extra_metadata -> 'mention_type_keys') = 'array'
                              AND (extra_metadata -> 'mention_type_keys') ? :mention_type_key
                            """
                        ),
                        {"mention_type_key": mention_type_key},
                    )
                return mention_type_key is not None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete mention type {mention_type_id!r}")
            raise
