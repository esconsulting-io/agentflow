from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
import json
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import and_, desc, exists, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.base import (
    CONVERSATION_GRANT_ACCESS_ORDER,
    CONVERSATION_OWNER_GRANT_SOURCE,
    CONVERSATION_TENANT_GRANTEE_ID,
    ConversationGrantAccessLevel,
    ConversationGrantData,
    validate_conversation_grant_source,
    validate_conversation_grant_values,
)
from agentflow_core.database.migration_models import (
    ArtifactInstance,
    Conversation,
    ConversationGrant,
    ConversationMarker,
    ConversationUserState,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope

logger = get_logger()


# Revoke managed grants no longer desired and upsert the desired ones; see reconcile_managed_conversation_grants.
_RECONCILE_MANAGED_GRANTS_SQL = """
                        WITH desired_grants AS (
                            SELECT *
                            FROM jsonb_to_recordset(CAST(:desired_grants_json AS jsonb)) AS desired(
                                id text,
                                grantee_type text,
                                grantee_id text,
                                access_level text,
                                grant_source text,
                                granted_by_user_id text,
                                created_at timestamp,
                                updated_at timestamp
                            )
                        ),
                        revoked_grants AS (
                            UPDATE conversation_grants AS stored
                            SET revoked_at = :now,
                                updated_at = :now
                            WHERE stored.conversation_id = :conversation_id
                              AND stored.revoked_at IS NULL
                              AND stored.grant_source = ANY(CAST(:managed_sources AS text[]))
                              AND stored.grant_source IS DISTINCT FROM :owner_source
                              AND stored.access_level IS DISTINCT FROM 'owner'
                              AND NOT EXISTS (
                                  SELECT 1
                                  FROM desired_grants AS desired
                                  WHERE desired.grantee_type = stored.grantee_type
                                    AND desired.grantee_id = stored.grantee_id
                              )
                            RETURNING stored.id
                        ),
                        upserted_grants AS (
                            INSERT INTO conversation_grants (
                                id,
                                conversation_id,
                                grantee_type,
                                grantee_id,
                                access_level,
                                grant_source,
                                granted_by_user_id,
                                created_at,
                                updated_at,
                                revoked_at
                            )
                            SELECT
                                COALESCE(active_grant.id, desired.id),
                                :conversation_id,
                                desired.grantee_type,
                                desired.grantee_id,
                                desired.access_level,
                                desired.grant_source,
                                desired.granted_by_user_id,
                                COALESCE(desired.created_at, :now),
                                COALESCE(desired.updated_at, :now),
                                NULL
                            FROM desired_grants AS desired
                            LEFT JOIN conversation_grants AS active_grant
                              ON active_grant.conversation_id = :conversation_id
                             AND active_grant.grantee_type = desired.grantee_type
                             AND active_grant.grantee_id = desired.grantee_id
                             AND active_grant.revoked_at IS NULL
                            WHERE NOT EXISTS (
                                SELECT 1
                                FROM conversation_grants AS protected_grant
                                WHERE protected_grant.conversation_id = :conversation_id
                                  AND protected_grant.grantee_type = desired.grantee_type
                                  AND protected_grant.grantee_id = desired.grantee_id
                                  AND protected_grant.revoked_at IS NULL
                                  AND (
                                      protected_grant.grant_source = :owner_source
                                      OR protected_grant.access_level = 'owner'
                                      OR protected_grant.grant_source IS NULL
                                      OR NOT (
                                          protected_grant.grant_source = ANY(CAST(:managed_sources AS text[]))
                                      )
                                  )
                            )
                            ON CONFLICT (id) DO UPDATE
                            SET access_level = EXCLUDED.access_level,
                                grant_source = EXCLUDED.grant_source,
                                granted_by_user_id = EXCLUDED.granted_by_user_id,
                                revoked_at = NULL,
                                updated_at = :now
                            WHERE conversation_grants.conversation_id = EXCLUDED.conversation_id
                              AND conversation_grants.grantee_type = EXCLUDED.grantee_type
                              AND conversation_grants.grantee_id = EXCLUDED.grantee_id
                              AND conversation_grants.grant_source IS DISTINCT FROM :owner_source
                              AND conversation_grants.access_level IS DISTINCT FROM 'owner'
                              AND (
                                  conversation_grants.revoked_at IS NOT NULL
                                  OR conversation_grants.grant_source = ANY(CAST(:managed_sources AS text[]))
                              )
                              AND ROW(
                                  conversation_grants.access_level,
                                  conversation_grants.grant_source,
                                  conversation_grants.granted_by_user_id,
                                  conversation_grants.revoked_at
                              ) IS DISTINCT FROM ROW(
                                  EXCLUDED.access_level,
                                  EXCLUDED.grant_source,
                                  EXCLUDED.granted_by_user_id,
                                  NULL
                              )
                            RETURNING id
                        )
                        SELECT
                            (SELECT count(*) FROM revoked_grants) AS revoked_count,
                            (SELECT count(*) FROM upserted_grants) AS upserted_count
                        """


def conversation_grant_id(conversation_id: str, grantee_type: str, grantee_id: str) -> str:
    key = f"{conversation_id}:{grantee_type}:{grantee_id}"
    return f"cg_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:24]}"


if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


@dataclass(frozen=True, slots=True)
class ConversationGrantStore:
    db: PostgreSQLSessionPool

    @staticmethod
    def _levels_satisfying(required_access_level: str) -> list[str]:
        if required_access_level not in CONVERSATION_GRANT_ACCESS_ORDER:
            raise ValueError(f"Unsupported conversation access level: {required_access_level}")
        required_rank = CONVERSATION_GRANT_ACCESS_ORDER[required_access_level]
        return [level for level, rank in CONVERSATION_GRANT_ACCESS_ORDER.items() if rank >= required_rank]

    @staticmethod
    def conversation_grant_exists(*, user_id: str, required_access_level: str) -> Any:
        allowed_levels = ConversationGrantStore._levels_satisfying(required_access_level)
        grant = exists().where(
            ConversationGrant.conversation_id == Conversation.id,
            ConversationGrant.revoked_at.is_(None),
            ConversationGrant.access_level.in_(allowed_levels),
            or_(
                and_(ConversationGrant.grantee_type == "user", ConversationGrant.grantee_id == user_id),
                and_(
                    ConversationGrant.grantee_type == "tenant",
                    ConversationGrant.grantee_id == CONVERSATION_TENANT_GRANTEE_ID,
                ),
            ),
        )

        source = ArtifactInstance.__table__.alias("skill_preview_source")
        parent = Conversation.__table__.alias("skill_preview_parent")
        editor = ConversationGrant.__table__.alias("skill_preview_editor")
        source_access = exists(
            select(1)
            .select_from(
                source.join(parent, parent.c.id == source.c.conversation_id).join(
                    editor, editor.c.conversation_id == parent.c.id
                )
            )
            .where(
                source.c.id == Conversation.origin_metadata["skill_preview_draft_id"].astext,
                source.c.artifact_type == "draft_skill",
                parent.c.id == Conversation.origin_metadata["skill_preview_draft_conversation_id"].astext,
                parent.c.scope_partition_key.is_not_distinct_from(Conversation.scope_partition_key),
                editor.c.grantee_type == "user",
                editor.c.grantee_id == user_id,
                editor.c.revoked_at.is_(None),
                editor.c.access_level.in_(("owner", "editor")),
            )
        )
        return and_(
            grant,
            or_(
                Conversation.origin_metadata["skill_preview_draft_id"].astext.is_(None),
                source_access,
            ),
        )

    @staticmethod
    def _user_state_id(conversation_id: str, user_id: str) -> str:
        return f"cus_{uuid.uuid5(uuid.NAMESPACE_URL, f'{conversation_id}:{user_id}').hex[:24]}"

    async def list_conversation_grants(
        self, conversation_id: str, *, session: AsyncSession | None = None
    ) -> list[ConversationGrantData]:
        """List active access grants for a conversation."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(ConversationGrant)
                    .where(
                        ConversationGrant.conversation_id == conversation_id,
                        ConversationGrant.revoked_at.is_(None),
                    )
                    .order_by(ConversationGrant.created_at.asc())
                )
                result = await scoped.execute(stmt)
                return [self._conversation_grant_to_data(grant) for grant in result.scalars().all()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list conversation grants for {conversation_id}")
            raise

    async def upsert_conversation_grant(
        self, grant: ConversationGrantData, *, session: AsyncSession | None = None
    ) -> ConversationGrantData:
        """Create or update an active conversation grant."""
        grantee_type, grantee_id, access_level = validate_conversation_grant_values(
            grant.grantee_type,
            grant.grantee_id,
            grant.access_level,
        )
        grant_source = validate_conversation_grant_source(grant.grant_source)
        now = utc_now_aware()
        try:
            async with write_scope(self.db, session) as session:
                stmt = (
                    select(ConversationGrant)
                    .where(
                        ConversationGrant.conversation_id == grant.conversation_id,
                        ConversationGrant.grantee_type == grantee_type,
                        ConversationGrant.grantee_id == grantee_id,
                    )
                    .order_by(
                        ConversationGrant.revoked_at.asc().nullsfirst(),
                        desc(ConversationGrant.updated_at),
                    )
                    .limit(1)
                )
                db_grant = (await session.execute(stmt)).scalar_one_or_none()
                if db_grant is None:
                    db_grant = ConversationGrant(
                        id=grant.id or conversation_grant_id(grant.conversation_id, grantee_type, grantee_id),
                        conversation_id=grant.conversation_id,
                        grantee_type=grantee_type,
                        grantee_id=grantee_id,
                        access_level=access_level,
                        grant_source=grant_source,
                        granted_by_user_id=grant.granted_by_user_id,
                        created_at=grant.created_at or now,
                        updated_at=grant.updated_at or now,
                    )
                    session.add(db_grant)
                else:
                    if db_grant.grant_source == CONVERSATION_OWNER_GRANT_SOURCE or db_grant.access_level == "owner":
                        raise ValueError("Owner grants cannot be changed through conversation grant upserts")
                    db_grant.access_level = access_level
                    db_grant.grant_source = grant_source
                    db_grant.granted_by_user_id = grant.granted_by_user_id
                    db_grant.revoked_at = None
                    db_grant.updated_at = now
                return self._conversation_grant_to_data(db_grant)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to upsert conversation grant for {grant.conversation_id}")
            raise

    async def revoke_conversation_grant(
        self, conversation_id: str, grant_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        """Soft-revoke an active conversation grant."""
        try:
            async with write_scope(self.db, session) as session:
                db_grant = await session.get(ConversationGrant, grant_id)
                if db_grant is None or db_grant.conversation_id != conversation_id or db_grant.revoked_at is not None:
                    return False
                now = utc_now_aware()
                db_grant.revoked_at = now
                db_grant.updated_at = now
                return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to revoke conversation grant {grant_id} for {conversation_id}")
            raise

    async def reconcile_managed_conversation_grants(
        self,
        conversation_id: str,
        desired_grants: Sequence[ConversationGrantData],
        *,
        managed_sources: Collection[str],
        session: AsyncSession | None = None,
    ) -> None:
        """Atomically replace API-managed grants while preserving user-controlled rows.

        The parent conversation lock serializes whole-policy reconciliation. It is intentionally
        acquired in a separate statement so a waiter receives a fresh READ COMMITTED snapshot
        before the set-based write runs.
        """
        validated_sources = sorted(
            source
            for source in (validate_conversation_grant_source(source) for source in managed_sources)
            if source is not None
        )
        if not validated_sources:
            return
        managed_source_set = set(validated_sources)
        desired_payload: list[dict[str, Any]] = []
        for grant in desired_grants:
            grantee_type, grantee_id, access_level = validate_conversation_grant_values(
                grant.grantee_type,
                grant.grantee_id,
                grant.access_level,
            )
            grant_source = validate_conversation_grant_source(grant.grant_source)
            if grant_source not in managed_source_set:
                continue
            desired_payload.append(
                {
                    "id": grant.id or conversation_grant_id(conversation_id, grantee_type, grantee_id),
                    "grantee_type": grantee_type,
                    "grantee_id": grantee_id,
                    "access_level": access_level,
                    "grant_source": grant_source,
                    "granted_by_user_id": grant.granted_by_user_id,
                    "created_at": grant.created_at.isoformat() if grant.created_at is not None else None,
                    "updated_at": grant.updated_at.isoformat() if grant.updated_at is not None else None,
                }
            )

        now = utc_now_aware()
        try:
            async with write_scope(self.db, session) as session:
                await session.execute(
                    select(Conversation.id).where(Conversation.id == conversation_id).with_for_update()
                )
                await session.execute(
                    text(_RECONCILE_MANAGED_GRANTS_SQL),
                    {
                        "conversation_id": conversation_id,
                        "desired_grants_json": json.dumps(desired_payload, separators=(",", ":")),
                        "managed_sources": validated_sources,
                        "owner_source": CONVERSATION_OWNER_GRANT_SOURCE,
                        "now": now,
                    },
                )
        except SQLAlchemyError as e:
            e.add_note(f"Failed to reconcile managed conversation grants for {conversation_id}")
            raise

    async def conversation_exists(self, conversation_id: str, *, session: AsyncSession | None = None) -> bool:
        """Return whether a conversation row exists in the current tenant."""
        try:
            async with session_scope(self.db, session) as scoped:
                result = await scoped.execute(select(Conversation.id).where(Conversation.id == conversation_id))
                return result.scalar_one_or_none() is not None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to check conversation existence conversation_id={conversation_id}")
            raise

    async def verify_conversation_access(
        self,
        conversation_id: str,
        user_id: str,
        *,
        required_access_level: ConversationGrantAccessLevel = "viewer",
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> bool:
        """Verify that a user or tenant grant authorizes access to a conversation."""
        _, validated_user_id, validated_access_level = validate_conversation_grant_values(
            "user",
            user_id,
            required_access_level,
            allow_owner_grant=True,
        )
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = select(Conversation.id).where(Conversation.id == conversation_id)
                if scope_partition_key is not None:
                    stmt = stmt.where(Conversation.scope_partition_key == scope_partition_key)
                stmt = stmt.where(
                    self.conversation_grant_exists(
                        user_id=validated_user_id,
                        required_access_level=validated_access_level,
                    )
                )
                result = await scoped.execute(stmt)
                return result.scalar_one_or_none() is not None
        except SQLAlchemyError as e:
            e.add_note(
                f"Failed to verify conversation access conversation_id={conversation_id} user_id={validated_user_id}"
            )
            raise

    async def get_accessible_conversation_ids(
        self,
        conversation_ids: Sequence[str],
        user_id: str,
        *,
        scope_partition_key: str | None = None,
        session: AsyncSession,
    ) -> set[str]:
        """Check the existing viewer-grant policy once for a bounded attachment batch."""
        if not conversation_ids:
            return set()
        _, validated_user_id, _ = validate_conversation_grant_values("user", user_id, "viewer")
        stmt = select(Conversation.id).where(
            Conversation.id.in_(conversation_ids),
            self.conversation_grant_exists(user_id=validated_user_id, required_access_level="viewer"),
        )
        if scope_partition_key is not None:
            stmt = stmt.where(Conversation.scope_partition_key == scope_partition_key)
        result = await session.execute(stmt)
        return set(result.scalars().all())

    @staticmethod
    def _conversation_mutation_grant(*, user_id: str, artifact_id: str | None) -> Any:
        """Editor access, or viewer access to a workflow conversation with an active review marker for the user.

        Workflow conversations remain viewer-only for tenant members, but an active global or user-targeted review
        marker delegates mutation so a tenant reviewer can complete the requested action. With ``artifact_id`` the
        marker must target that artifact; without it, any active artifact review marker in the conversation counts.
        """
        marker_filters = [
            ConversationMarker.conversation_id == Conversation.id,
            ConversationMarker.kind == "needs_review",
            ConversationMarker.state == "active",
            ConversationMarker.source_type == "artifact",
            or_(ConversationMarker.user_id.is_(None), ConversationMarker.user_id == user_id),
        ]
        if artifact_id is not None:
            marker_filters.append(ConversationMarker.source_id == artifact_id)
        return or_(
            ConversationGrantStore.conversation_grant_exists(user_id=user_id, required_access_level="editor"),
            and_(
                Conversation.origin_type == "workflow_chat",
                ConversationGrantStore.conversation_grant_exists(user_id=user_id, required_access_level="viewer"),
                exists().where(*marker_filters),
            ),
        )

    async def verify_artifact_mutation_access(
        self,
        conversation_id: str,
        artifact_id: str,
        user_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Authorize artifact writes for editors or workflow reviewers with an active marker on that artifact."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = select(Conversation.id).where(
                    Conversation.id == conversation_id,
                    self._conversation_mutation_grant(user_id=user_id, artifact_id=artifact_id),
                )
                result = await scoped.execute(stmt)
                return result.scalar_one_or_none() is not None
        except SQLAlchemyError as e:
            e.add_note(
                f"Failed to verify artifact mutation access conversation_id={conversation_id} "
                f"artifact_id={artifact_id} user_id={user_id}"
            )
            raise

    async def verify_attachment_upload_access(
        self,
        conversation_id: str,
        user_id: str,
        *,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> bool:
        """Authorize adding a file to a conversation for editors or workflow reviewers with an active marker."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = select(Conversation.id).where(
                    Conversation.id == conversation_id,
                    self._conversation_mutation_grant(user_id=user_id, artifact_id=None),
                )
                if scope_partition_key is not None:
                    stmt = stmt.where(Conversation.scope_partition_key == scope_partition_key)
                result = await scoped.execute(stmt)
                return result.scalar_one_or_none() is not None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to verify attachment upload access conversation_id={conversation_id} user_id={user_id}")
            raise

    async def mark_conversation_read(
        self,
        conversation_id: str,
        user_id: str,
        *,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> datetime | None:
        """Stamp per-user ``last_read_at`` for a grant-visible conversation."""
        try:
            async with write_scope(self.db, session) as session:
                now = utc_now_aware()
                access_stmt = select(Conversation.id).where(
                    Conversation.id == conversation_id,
                    Conversation.live(),
                    Conversation.scope_partition_key.is_not_distinct_from(scope_partition_key),
                    self.conversation_grant_exists(user_id=user_id, required_access_level="viewer"),
                )
                if (await session.execute(access_stmt)).scalar_one_or_none() is None:
                    return None

                await session.execute(
                    pg_insert(ConversationUserState)
                    .values(
                        id=self._user_state_id(conversation_id, user_id),
                        conversation_id=conversation_id,
                        user_id=user_id,
                        last_read_at=now,
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[ConversationUserState.conversation_id, ConversationUserState.user_id],
                        set_={
                            "last_read_at": now,
                            "updated_at": now,
                        },
                    )
                )

                return now
        except SQLAlchemyError as e:
            e.add_note(f"Failed to mark conversation read conversation_id={conversation_id} user_id={user_id}")
            raise

    async def conversation_access_levels(
        self,
        session: AsyncSession,
        conversation_ids: list[str],
        *,
        user_id: str | None,
    ) -> dict[str, str]:
        if not conversation_ids or not user_id:
            return {}
        result = await session.execute(
            select(ConversationGrant.conversation_id, ConversationGrant.access_level).where(
                ConversationGrant.conversation_id.in_(conversation_ids),
                ConversationGrant.revoked_at.is_(None),
                or_(
                    and_(ConversationGrant.grantee_type == "user", ConversationGrant.grantee_id == user_id),
                    and_(
                        ConversationGrant.grantee_type == "tenant",
                        ConversationGrant.grantee_id == CONVERSATION_TENANT_GRANTEE_ID,
                    ),
                ),
            )
        )
        levels: dict[str, str] = {}
        for conversation_id, access_level in result.all():
            key = str(conversation_id)
            existing = levels.get(key)
            if (
                existing is None
                or CONVERSATION_GRANT_ACCESS_ORDER[str(access_level)] > CONVERSATION_GRANT_ACCESS_ORDER[existing]
            ):
                levels[key] = str(access_level)
        return levels

    @staticmethod
    def _conversation_grant_to_data(db_grant: ConversationGrant) -> ConversationGrantData:
        return ConversationGrantData(
            id=db_grant.id,
            conversation_id=db_grant.conversation_id,
            grantee_type=db_grant.grantee_type,
            grantee_id=db_grant.grantee_id,
            access_level=db_grant.access_level,
            grant_source=db_grant.grant_source,
            granted_by_user_id=db_grant.granted_by_user_id,
            created_at=db_grant.created_at,
            updated_at=db_grant.updated_at,
            revoked_at=db_grant.revoked_at,
        )
