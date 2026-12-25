"""Conversation ownership, origin, context references and metadata in one tenant database."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import TYPE_CHECKING, Any, cast as typing_cast
import uuid

from sqlalchemy import (
    CursorResult,
    cast,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database import response_write_fences, row_mapping
from agentflow_core.database.base import (
    CONVERSATION_GRANT_ACCESS_ORDER,
    CONVERSATION_OWNER_GRANT_SOURCE,
    ConversationContextRefData,
    ConversationData,
    ConversationGrantData,
    dedupe_conversation_context_refs,
    validate_conversation_grant_source,
    validate_conversation_grant_values,
)
from agentflow_core.database.conversation_grant_store import ConversationGrantStore, conversation_grant_id
from agentflow_core.database.conversation_read_store import ConversationReadStore
from agentflow_core.database.conversation_stream_notifications import (
    notify_conversation_stream_changed,
)
from agentflow_core.database.conversation_title_store import TITLE_STATE_KEY, TitleState
from agentflow_core.database.migration_models import (
    Conversation,
    ConversationContextRef,
    ConversationGrant,
)
from agentflow_core.identity.display import authenticated_profile_observation, record_profiles
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


@dataclass(frozen=True, slots=True)
class ConversationStore:
    db: PostgreSQLSessionPool

    @staticmethod
    def _context_ref_id(
        conversation_id: str,
        ref_system: str,
        ref_type: str,
        ref_id: str,
        relationship: str,
    ) -> str:
        key = f"{conversation_id}:{ref_system}:{ref_type}:{ref_id}:{relationship}"
        return f"ccr_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:24]}"

    async def update_conversation(
        self, conversation_id: str, updates: Mapping[str, object], *, session: AsyncSession | None = None
    ) -> ConversationData | None:
        """Update a conversation. A caller-supplied session owns the commit, and with it the stream wake."""
        try:
            async with write_scope(self.db, session) as scoped:
                await response_write_fences.fence_current_root_turn(scoped, conversation_id)
                db_conversation = await scoped.get(Conversation, conversation_id)
                if not db_conversation:
                    return None

                if "title" in updates:
                    # Every ordinary title mutation is a manual rename. Generated writes use the fenced title store.

                    state = TitleState(mode="manual")
                    metadata = (
                        cast(updates["metadata"], JSONB) if "metadata" in updates else Conversation.extra_metadata
                    )
                    updates = {
                        **updates,
                        "metadata": metadata.op("||")(cast({TITLE_STATE_KEY: state.model_dump()}, JSONB)),
                    }
                row_mapping.apply_updates(db_conversation, updates)
                db_conversation.updated_at = utc_now_aware()
                await scoped.flush()
                await scoped.refresh(db_conversation)  # an archive writes archived_at as a SQL expression
                has_busy = await ConversationReadStore(self.db).conversation_has_active_agent_run(
                    scoped, conversation_id
                )
            if session is None:
                await notify_conversation_stream_changed(conversation_id)
            return row_mapping.conversation_to_data(db_conversation, has_active_generation=has_busy)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update conversation {conversation_id}")
            raise

    # Conversation operations
    async def create_conversation(
        self,
        conversation: ConversationData,
        *,
        current_principal: Callable[[], AuthenticatedPrincipal | None],
        session: AsyncSession | None = None,
    ) -> ConversationData:
        """Create a new conversation."""
        owns_session = session is None
        try:
            async with session_scope(self.db, session) as session:
                db_conversation = Conversation(
                    id=conversation.id,
                    owner_user_id=conversation.owner_user_id,
                    title=conversation.title,
                    agent_id=conversation.agent_id,
                    extra_metadata=conversation.metadata,
                    origin_type=conversation.origin_type,
                    origin_id=conversation.origin_id,
                    origin_metadata=conversation.origin_metadata,
                    scope_partition_key=conversation.scope_partition_key,
                    creation_scope=conversation.creation_scope.model_dump(mode="json")
                    if conversation.creation_scope is not None
                    else None,
                    created_at=conversation.created_at,
                    updated_at=conversation.updated_at,
                    archived_at=conversation.archived_at,
                    replay_version=conversation.replay_version,
                )
                session.add(db_conversation)
                now = conversation.created_at
                grants = list(conversation.access_grants)
                if conversation.owner_user_id:
                    grants.insert(
                        0,
                        ConversationGrantData(
                            conversation_id=conversation.id,
                            grantee_type="user",
                            grantee_id=conversation.owner_user_id,
                            access_level="owner",
                            grant_source=CONVERSATION_OWNER_GRANT_SOURCE,
                            granted_by_user_id=conversation.owner_user_id,
                        ),
                    )
                deduped_grants: dict[tuple[str, str], tuple[ConversationGrantData, str, str, str, str | None]] = {}
                for grant in grants:
                    grant_source = validate_conversation_grant_source(grant.grant_source)
                    is_owner_grant = (
                        grant_source == CONVERSATION_OWNER_GRANT_SOURCE
                        and grant.grantee_type == "user"
                        and grant.grantee_id == conversation.owner_user_id
                    )
                    grantee_type, grantee_id, access_level = validate_conversation_grant_values(
                        grant.grantee_type,
                        grant.grantee_id,
                        grant.access_level,
                        allow_owner_grant=is_owner_grant,
                    )
                    grant_key = (grantee_type, grantee_id)
                    existing = deduped_grants.get(grant_key)
                    if (
                        existing
                        and CONVERSATION_GRANT_ACCESS_ORDER[existing[3]]
                        >= CONVERSATION_GRANT_ACCESS_ORDER[access_level]
                    ):
                        continue
                    deduped_grants[grant_key] = (grant, grantee_type, grantee_id, access_level, grant_source)
                for grant, grantee_type, grantee_id, access_level, grant_source in deduped_grants.values():
                    session.add(
                        ConversationGrant(
                            id=grant.id or conversation_grant_id(conversation.id, grantee_type, grantee_id),
                            conversation_id=conversation.id,
                            grantee_type=grantee_type,
                            grantee_id=grantee_id,
                            access_level=access_level,
                            grant_source=grant_source,
                            granted_by_user_id=grant.granted_by_user_id,
                            created_at=grant.created_at or now,
                            updated_at=grant.updated_at or now,
                            revoked_at=grant.revoked_at,
                        )
                    )
                for ref in dedupe_conversation_context_refs(conversation.context_refs):
                    relationship = ref.relationship
                    session.add(
                        ConversationContextRef(
                            id=ref.id
                            or self._context_ref_id(
                                conversation.id,
                                ref.ref_system,
                                ref.ref_type,
                                ref.ref_id,
                                relationship,
                            ),
                            conversation_id=conversation.id,
                            ref_system=ref.ref_system,
                            ref_type=ref.ref_type,
                            ref_id=ref.ref_id,
                            relationship=relationship,
                            label=ref.label,
                            extra_metadata=ref.metadata,
                            created_at=ref.created_at or now,
                            updated_at=ref.updated_at or now,
                        )
                    )

                principal = current_principal()
                if principal is not None and principal.user_id == conversation.owner_user_id:
                    observation = authenticated_profile_observation(
                        principal,
                        partition_key=conversation.scope_partition_key,
                        observed_at=datetime.now(timezone.utc),
                    )
                    if observation is not None:
                        await record_profiles(session, [observation])
                if owns_session:
                    await session.commit()
                else:
                    await session.flush()
                return row_mapping.conversation_to_data(db_conversation)

        except SQLAlchemyError as e:
            e.add_note(f"Failed to create conversation {conversation.id}")
            raise

    async def get_conversation(
        self,
        conversation_id: str,
        user_id: str | None = None,
        *,
        scope_partition_key: str | None = None,
        scope_partition_keys: tuple[str, ...] | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationData | None:
        """Get a conversation by ID."""
        try:
            async with session_scope(self.db, session) as scoped:
                db_conversation = await scoped.get(Conversation, conversation_id)
                if db_conversation is None:
                    return None
                conversation_scope_partition = typing_cast(Any, db_conversation).scope_partition_key
                if scope_partition_key is not None and conversation_scope_partition != scope_partition_key:
                    return None
                if scope_partition_keys is not None and conversation_scope_partition not in scope_partition_keys:
                    return None
                reads = ConversationReadStore(self.db)
                summary = (await reads.conversation_page_summaries(scoped, [conversation_id])).get(conversation_id)
                if summary is None:
                    return None
                latest_status, positive, negative, has_busy = summary
                read_states = await reads.conversation_read_states(scoped, [conversation_id], user_id=user_id)
                access_levels = await ConversationGrantStore(self.db).conversation_access_levels(
                    scoped, [conversation_id], user_id=user_id
                )
                return row_mapping.conversation_to_data(
                    db_conversation,
                    has_active_generation=has_busy,
                    latest_run_status=latest_status,
                    has_positive_feedback=positive,
                    has_negative_feedback=negative,
                    last_read_at=read_states.get(conversation_id),
                    access_level=access_levels.get(conversation_id),
                )

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation {conversation_id}")
            raise

    async def find_conversation_by_origin(
        self,
        *,
        owner_user_id: str,
        origin_type: str,
        origin_id: str,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationData | None:
        """Return the conversation that matches ``(owner_user_id, origin_type, origin_id)``.

        Backed by the partial unique index ``ix_conversations_owner_origin_origin_id``
        (``origin_id IS NOT NULL``). Used by origin-based dedup callers
        (system, workflow, embedded, etc.) so the conversation id stays an
        opaque server-generated value instead of leaking the origin key.
        """
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(Conversation)
                    .where(
                        Conversation.owner_user_id == owner_user_id,
                        Conversation.origin_type == origin_type,
                        Conversation.origin_id == origin_id,
                        (
                            Conversation.scope_partition_key.is_(None)
                            if scope_partition_key is None
                            else Conversation.scope_partition_key == scope_partition_key
                        ),
                    )
                    .limit(1)
                )
                db_conversation = (await scoped.execute(stmt)).scalar_one_or_none()
                if not db_conversation:
                    return None
                has_busy = await ConversationReadStore(self.db).conversation_has_active_agent_run(
                    scoped,
                    db_conversation.id,
                )
                return row_mapping.conversation_to_data(
                    db_conversation,
                    has_active_generation=has_busy,
                )
        except SQLAlchemyError as e:
            e.add_note(
                f"Failed to find conversation by origin owner_user_id={owner_user_id} origin_type={origin_type} "
                f"origin_id={origin_id}"
            )
            raise

    async def merge_conversation_metadata(
        self,
        conversation_id: str,
        metadata_delta: JsonObject,
        *,
        preserve_existing: bool = False,
        session: AsyncSession | None = None,
    ) -> None:
        """Merge metadata_delta into conversation metadata in one atomic JSONB ``||`` UPDATE, without a prior read."""
        try:
            async with write_scope(self.db, session) as scoped:
                await response_write_fences.fence_current_root_turn(scoped, conversation_id)
                current = "COALESCE(extra_metadata::jsonb, '{}'::jsonb)"
                delta = "CAST(:delta AS jsonb)"
                merged = f"{delta} || {current}" if preserve_existing else f"{current} || {delta}"
                stmt = text(
                    f"""
                    UPDATE conversations
                    SET extra_metadata = ({merged}),
                    updated_at = :updated_at
                    WHERE id = :conversation_id
                    """  # noqa: S608  # QRY-5[literal-fragment]: fixed jsonb merge expressions chosen by a bool
                )
                result = await scoped.execute(
                    stmt,
                    {
                        "delta": json.dumps(metadata_delta),
                        "updated_at": utc_now_aware(),
                        "conversation_id": conversation_id,
                    },
                )
            if (typing_cast(CursorResult[Any], result).rowcount or 0) > 0 and session is None:  # stubs: DML is Result
                await notify_conversation_stream_changed(conversation_id)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to merge conversation metadata for {conversation_id}")
            raise

    async def delete_conversation(self, conversation_id: str, *, session: AsyncSession | None = None) -> bool:
        """Delete a conversation and all related data."""
        try:
            async with write_scope(self.db, session) as scoped:
                db_conversation = await scoped.get(Conversation, conversation_id)
                if not db_conversation:
                    return False

                await scoped.delete(db_conversation)
            if session is None:
                await notify_conversation_stream_changed(conversation_id)
            return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete conversation {conversation_id}")
            raise

    async def replace_conversation_context_refs(
        self, conversation_id: str, refs: Sequence[ConversationContextRefData], *, session: AsyncSession | None = None
    ) -> list[ConversationContextRefData]:
        """Replace a conversation's context refs with the provided exact set."""
        now = utc_now_aware()
        desired_refs = dedupe_conversation_context_refs(refs)
        desired_by_key: dict[tuple[str, str, str, str], ConversationContextRefData] = {}
        for ref in desired_refs:
            relationship = ref.relationship
            desired_by_key[(ref.ref_system, ref.ref_type, ref.ref_id, relationship)] = ref.model_copy(
                update={"conversation_id": conversation_id, "relationship": relationship}
            )

        try:
            async with write_scope(self.db, session) as session:
                await response_write_fences.fence_current_root_turn(session, conversation_id)
                result = await session.execute(
                    select(ConversationContextRef).where(ConversationContextRef.conversation_id == conversation_id)
                )
                existing_by_key = {
                    (db_ref.ref_system, db_ref.ref_type, db_ref.ref_id, db_ref.relationship): db_ref
                    for db_ref in result.scalars().all()
                }

                persisted_refs: list[ConversationContextRef] = []
                for key, db_ref in existing_by_key.items():
                    if key not in desired_by_key:
                        await session.delete(db_ref)

                for key, ref in desired_by_key.items():
                    db_ref = existing_by_key.get(key)
                    if db_ref is None:
                        db_ref = ConversationContextRef(
                            id=ref.id
                            or self._context_ref_id(
                                conversation_id,
                                ref.ref_system,
                                ref.ref_type,
                                ref.ref_id,
                                ref.relationship,
                            ),
                            conversation_id=conversation_id,
                            ref_system=ref.ref_system,
                            ref_type=ref.ref_type,
                            ref_id=ref.ref_id,
                            relationship=ref.relationship,
                            label=ref.label,
                            extra_metadata=ref.metadata,
                            created_at=ref.created_at or now,
                            updated_at=ref.updated_at or now,
                        )
                        session.add(db_ref)
                    else:
                        db_ref.label = ref.label
                        db_ref.extra_metadata = ref.metadata
                        db_ref.updated_at = ref.updated_at or now
                    persisted_refs.append(db_ref)

                await session.flush()  # load server defaults before the scope commits
                return [row_mapping.conversation_context_ref_to_data(db_ref) for db_ref in persisted_refs]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to replace conversation context refs for {conversation_id}")
            raise


_ACCESS_GRANT_INPUT_FIELDS = frozenset(
    {
        "grantee_type",
        "grantee_id",
        "access_level",
        "grant_source",
    }
)
_CONTEXT_REF_INPUT_FIELDS = frozenset(
    {
        "ref_system",
        "ref_type",
        "ref_id",
        "relationship",
        "label",
        "metadata",
    }
)


def build_access_grant_rows(
    conversation_id: str,
    access_grants: Sequence[ConversationGrantData | Mapping[str, Any]] | None,
) -> list[ConversationGrantData]:
    prepared: list[ConversationGrantData] = []
    for grant in access_grants or ():
        if isinstance(grant, ConversationGrantData):
            prepared.append(grant.model_copy(update={"conversation_id": conversation_id}))
            continue
        if isinstance(grant, Mapping):
            unknown_fields = set(grant) - _ACCESS_GRANT_INPUT_FIELDS
            if unknown_fields:
                raise ValueError(f"Conversation access grant contains unsupported keys: {sorted(unknown_fields)}")
            prepared.append(
                ConversationGrantData(
                    conversation_id=conversation_id,
                    **dict(grant),
                )
            )
            continue
        raise ValueError("Conversation access_grants entries must be objects")
    return prepared


def build_context_ref_rows(
    conversation_id: str,
    context_refs: Sequence[ConversationContextRefData | Mapping[str, Any]] | None,
) -> list[ConversationContextRefData]:
    prepared: list[ConversationContextRefData] = []
    for ref in context_refs or ():
        if isinstance(ref, ConversationContextRefData):
            prepared.append(ref.model_copy(update={"conversation_id": conversation_id}))
            continue
        if isinstance(ref, Mapping):
            unknown_fields = set(ref) - _CONTEXT_REF_INPUT_FIELDS
            if unknown_fields:
                raise ValueError(f"Conversation context ref contains unsupported keys: {sorted(unknown_fields)}")
            ref_payload = dict(ref)
            if ref_payload.get("metadata") is None:
                ref_payload.pop("metadata", None)
            elif not isinstance(ref_payload["metadata"], dict):
                raise ValueError("Conversation context ref metadata must be a JSON object")
            prepared.append(
                ConversationContextRefData(
                    conversation_id=conversation_id,
                    **ref_payload,
                )
            )
            continue
        raise ValueError("Conversation context_refs entries must be objects")
    return dedupe_conversation_context_refs(prepared)
