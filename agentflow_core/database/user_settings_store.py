"""Read and update personal settings using the caller's tenant sessions."""

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.base import UserSettingsData
from agentflow_core.database.migration_models import UserSettings
from agentflow_core.database.session_host import SessionHost
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.settings_merge import merge_settings_objects


@dataclass(frozen=True, slots=True)
class UserSettingsStore:
    db: SessionHost

    async def get_user_settings(self, user_id: str, *, session: AsyncSession | None = None) -> UserSettingsData | None:
        """Get user settings by Auth0 user ID."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = select(UserSettings).where(UserSettings.user_id == user_id)
                result = await scoped.execute(stmt)
                db_settings = result.scalar_one_or_none()
                return self._user_settings_to_data(db_settings) if db_settings else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get user settings for {user_id}")
            raise

    async def upsert_user_settings(
        self,
        user_id: str,
        settings: JsonObject,
        *,
        validate_merged: Callable[[object], JsonObject],
        session: AsyncSession | None = None,
    ) -> UserSettingsData:
        """Create or atomically deep-merge user settings.

        Args:
            user_id: Auth0 user ID string
            settings: Partial settings dictionary
        """
        try:
            async with write_scope(self.db, session) as session:
                now = utc_now_aware()
                await session.execute(
                    pg_insert(UserSettings)
                    .values(
                        user_id=user_id,
                        settings={},
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(index_elements=[UserSettings.user_id])
                )
                stmt = select(UserSettings).where(UserSettings.user_id == user_id).with_for_update()
                result = await session.execute(stmt)
                db_settings = result.scalar_one_or_none()
                if db_settings is None:
                    raise ValueError(f"User settings row not found after insert for {user_id}")
                existing_settings = validate_merged(db_settings.settings)
                merged_settings = merge_settings_objects(existing_settings, settings)
                db_settings.settings = validate_merged(merged_settings)
                db_settings.updated_at = now
                return self._user_settings_to_data(db_settings)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to upsert user settings for {user_id}")
            raise

    async def replace_user_settings(
        self, user_id: str, settings: JsonObject, *, session: AsyncSession | None = None
    ) -> UserSettingsData:
        """Create or atomically replace a user's settings document."""
        try:
            async with write_scope(self.db, session) as session:
                now = utc_now_aware()
                await session.execute(
                    pg_insert(UserSettings)
                    .values(
                        user_id=user_id,
                        settings={},
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(index_elements=[UserSettings.user_id])
                )
                stmt = select(UserSettings).where(UserSettings.user_id == user_id).with_for_update()
                result = await session.execute(stmt)
                db_settings = result.scalar_one_or_none()
                if db_settings is None:
                    raise ValueError(f"User settings row not found after insert for {user_id}")
                db_settings.settings = settings
                db_settings.updated_at = now
                return self._user_settings_to_data(db_settings)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to replace user settings for {user_id}")
            raise

    def _user_settings_to_data(self, db_settings: UserSettings) -> UserSettingsData:
        return UserSettingsData(
            id=str(db_settings.id),
            user_id=db_settings.user_id,  # Auth0 user ID string
            settings=db_settings.settings,
            created_at=db_settings.created_at,
            updated_at=db_settings.updated_at,
        )
