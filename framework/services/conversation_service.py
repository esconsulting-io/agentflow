"""
Conversation service for managing conversations, messages, and chat history.
"""

import asyncio
from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from typing import TYPE_CHECKING, Any
import uuid

if TYPE_CHECKING:
    from framework.services.response_write_fences import SelectedResponseWriter
    from framework.tools.runtime_context import ToolRuntimeContext

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.conversation_pages import ConversationPage, ConversationPageFilters, ConversationPagePosition
from framework.conversation_visibility import ConversationReadVisibility
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, constraint_name, sqlstate
from framework.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR,
    CONVERSATION_ATTENTION_STATUSES,
    CONVERSATION_GRANT_ACCESS_LEVELS,
    CONVERSATION_GRANT_ACCESS_ORDER,
    CONVERSATION_MARKER_KINDS,
    CONVERSATION_MARKER_SOURCE_TYPES,
    CONVERSATION_MARKER_STATES,
    CONVERSATION_ORIGIN_TYPES,
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    CONVERSATION_RUN_STATUSES,
    CONVERSATION_RUN_TERMINAL_STATUSES,
    SYSTEM_EVENT_PART_TYPE,
    ConversationContextRefData,
    ConversationData,
    ConversationGrantData,
    ConversationInboxCountsData,
    ConversationMarkerData,
    ConversationPartData,
    ConversationRecallMatch,
    ConversationRunData,
    GoalBackgroundTurnCountsData,
    dedupe_conversation_context_refs,
    json_object_arg,
    validate_conversation_grant_source,
    validate_conversation_grant_values,
    validate_conversation_origin_type_filter,
)
from framework.database.connection import get_current_tenant, get_database
from framework.execution.runtime_partition import current_runtime_creation_scope, current_runtime_scope_partition
from framework.goals.metadata import validate_goal_metadata_update
from framework.guardrails.constants import GuardrailEvaluationStatus
from framework.identity.principal import parse_canonical_principal_id
from framework.llm.utils import RESPONSE_CHAINING_PROVIDERS
from framework.logging.enhanced_logger import get_logger
from framework.prompts.context_aggregation import (
    TURN_INPUT_ENRICHMENT_KEY,
    extract_turn_input_content,
)
from framework.services.agent_lab_conversations import (
    AGENT_LAB_CANDIDATES_KEY,
    AGENT_LAB_CONVERSATION_ID_KEY,
    AGENT_LAB_METADATA_KEY,
)
from framework.services.execution_contract import TERMINAL_OUTCOME_INCOMPLETE
from framework.streaming.conversation_stream_notifications import notify_conversation_stream_changed
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()

# How long an in-flight run may go without a liveness stamp before recovery
# treats it as abandoned. This is *not* a run duration budget: a live run
# refreshes ``updated_at`` every ``CONVERSATION_RUN_FRESHNESS_INTERVAL`` (60s)
# for as long as it executes, so a legitimately long run is never stale. The
# window is a multiple of that heartbeat, so tripping it means the owning
# process stopped stamping entirely — it crashed, was cancelled mid-shutdown,
# or lost its host.
STALE_CONVERSATION_RUN_AFTER = timedelta(minutes=15)

# Both orphan recovery paths — the targeted compare-and-set and the bulk sweep —
# write the same shape, so a recovered run is indistinguishable by whichever
# noticed it first.
ORPHANED_RUN_ERROR_INFO = {
    "error_type": "OrphanedConversationRun",
    "error_message": "Conversation run lost its owner before it settled.",
    "terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE,
    "recovered": True,
}

# Ceiling on rows a single sweep pass will terminalise for one tenant.
ORPHANED_RUN_SWEEP_LIMIT = 500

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


async def _notify_run_terminal(settled: ConversationRunData | None) -> None:
    """Queue a completion callback for a run this caller just terminalised.

    ``settled`` is ``None`` when the compare-and-set matched nothing — the run
    was already terminal, so another caller owns its notification and this one
    stays silent. That is what makes delivery once-per-run without a separate
    guard.

    Failures never propagate. The run's durable outcome is already committed,
    and a lost notification degrades to the receiver's own deadline rather than
    corrupting the run it describes.
    """
    if settled is None or settled.status not in CONVERSATION_RUN_TERMINAL_STATUSES:
        return
    from framework.services.run_callback_delivery import enqueue_run_completion_callback

    try:
        await enqueue_run_completion_callback(
            run_id=settled.id,
            conversation_id=settled.conversation_id,
            message_id=settled.message_id,
            run_status=settled.status,
        )
    except Exception:  # noqa: BLE001 — a lost notification must not fail the run it describes
        logger.warning(
            f"Failed to queue completion callback for run {settled.id}",
            event="run_callback.enqueue_failed",
            data={"run_id": settled.id, "conversation_id": settled.conversation_id},
        )


def is_stale_conversation_run(run: ConversationRunData) -> bool:
    """Whether an in-flight run has missed liveness stamps long enough to be abandoned.

    Compares ``updated_at`` — refreshed on a heartbeat while the run executes —
    rather than ``started_at``, so run duration alone never makes a run stale.
    """
    if run.status not in CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES:
        return False
    last_seen = run.updated_at or run.started_at
    if last_seen is None:
        return False
    if last_seen.tzinfo is not None and last_seen.utcoffset() is not None:
        last_seen = last_seen.astimezone(timezone.utc).replace(tzinfo=None)
    return utc_now_naive() - last_seen > STALE_CONVERSATION_RUN_AFTER


def _validate_conversation_list_read_filters(
    *,
    access_level: str | None,
    unread: bool | None,
    viewer_user_id: str | None,
) -> None:
    if access_level is not None and access_level not in CONVERSATION_GRANT_ACCESS_LEVELS:
        raise ValueError(f"Unsupported conversation access level: {access_level}")
    if access_level is not None and viewer_user_id is None:
        raise ValueError("access_level filter requires a viewer user id")
    if unread is not None and viewer_user_id is None:
        raise ValueError("unread filter requires a viewer user id")


def _validate_conversation_owner_filter(owner_user_id: str | None) -> str | None:
    if owner_user_id is None:
        return None
    try:
        return parse_canonical_principal_id(owner_user_id).user_id
    except ValueError as exc:
        raise ValueError("owner_user_id must be a canonical principal ID") from exc


def _validate_conversation_owner_ids_filter(owner_user_ids: Sequence[str] | None) -> list[str] | None:
    if owner_user_ids is None:
        return None
    if not owner_user_ids:
        raise ValueError("owner_user_ids must contain canonical principal IDs")
    try:
        return [parse_canonical_principal_id(owner_user_id).user_id for owner_user_id in owner_user_ids]
    except ValueError as exc:
        raise ValueError("owner_user_ids must contain canonical principal IDs") from exc


def _validate_conversation_feedback_filter(feedback: str | None) -> str | None:
    if feedback is None:
        return None
    if feedback not in {"positive", "negative", "none"}:
        raise ValueError(f"Unsupported conversation feedback filter: {feedback}")
    return feedback


def _validate_conversation_metadata_key_filter(metadata_key: str | None) -> None:
    if metadata_key is None:
        return
    if not isinstance(metadata_key, str) or not metadata_key or metadata_key != metadata_key.strip():
        raise ValueError("conversation metadata_key filter must be a non-empty canonical string")


def _validate_conversation_metadata_contains_filter(metadata_contains: dict[str, Any] | None) -> None:
    if metadata_contains is None:
        return
    if not isinstance(metadata_contains, dict) or not metadata_contains:
        raise ValueError("conversation metadata_contains filter must be a non-empty JSON object")


def _validate_conversation_attention_viewer_scope(
    *,
    attention_user_id: str | None,
    viewer_user_id: str | None,
) -> None:
    if attention_user_id is not None and viewer_user_id is not None and attention_user_id != viewer_user_id:
        raise ValueError("conversation filters require attention_user_id and viewer_user_id to match")


def is_duplicate_conversation_part_error(exc: Exception) -> bool:
    """Return true when an exception chain points at an existing conversation part id."""
    cursor: Exception | None = exc
    while cursor is not None:
        if (
            isinstance(cursor, IntegrityError)
            and sqlstate(cursor) == PG_UNIQUE_VIOLATION
            and constraint_name(cursor) == "conversation_parts_pkey"
        ):
            return True
        message = str(cursor).lower()
        if "unique constraint failed: conversation_parts.id" in message:
            return True
        next_cause = cursor.__cause__
        cursor = next_cause if isinstance(next_cause, Exception) else None
    return False


def validate_last_response_model(model: Any) -> str:
    """Validate the model name stored alongside a persisted ``response_id``.

    Module level because ``ResponseChainManager`` validates the same value on
    the way in; a private classmethod reached from another module is a
    contradiction, not an encapsulation.
    """
    if not isinstance(model, str) or not model:
        raise ValueError("model must be a non-empty string")
    if model != model.strip():
        raise ValueError("model cannot include leading or trailing whitespace")
    return model


class ConversationService:
    """Service for managing conversations and messages."""

    DEFAULT_SEQ_BLOCK_SIZE = 65536
    MEMORY_CHECKPOINT_METADATA_KEY = "llm_memory_checkpoint"
    LAST_RESPONSE_ID_METADATA_KEY = "llm_last_response_id"
    SCOPED_MEMORY_CHECKPOINTS_METADATA_KEY = "llm_scoped_memory_checkpoints"

    @staticmethod
    def scoped_state_key(scope: str) -> str:
        """Return a stable metadata key for agent-scoped accelerator state."""
        return hashlib.sha256(scope.encode("utf-8")).hexdigest()

    @staticmethod
    def _validate_scope_key(scope_key: str) -> None:
        if not isinstance(scope_key, str) or not scope_key or scope_key != scope_key.strip():
            raise ValueError("scope_key must be a non-empty canonical string")

    @staticmethod
    def _validate_last_response_provider(provider: Any) -> str:
        valid = f"provider must be one of: {', '.join(sorted(RESPONSE_CHAINING_PROVIDERS))}"
        if not isinstance(provider, str) or not provider:
            raise ValueError(valid)
        if provider != provider.strip():
            raise ValueError("provider cannot include leading or trailing whitespace")
        if provider not in RESPONSE_CHAINING_PROVIDERS:
            raise ValueError(valid)
        return provider

    @staticmethod
    def _validate_last_response_id(response_id: Any) -> str:
        if not isinstance(response_id, str) or not response_id:
            raise ValueError("response_id must be a non-empty string")
        if response_id != response_id.strip():
            raise ValueError("response_id cannot include leading or trailing whitespace")
        return response_id

    @staticmethod
    def _deserialize_last_response_state(value: Any) -> tuple[str, str, str] | None:
        if not isinstance(value, dict):
            return None
        try:
            provider = ConversationService._validate_last_response_provider(value.get("provider"))
            response_id = ConversationService._validate_last_response_id(value.get("response_id"))
            model = validate_last_response_model(value.get("model"))
        except ValueError:
            return None
        return provider, response_id, model

    @staticmethod
    def _get_scoped_metadata_value(metadata: Mapping[str, Any], collection_key: str, scope_key: str) -> Any:
        ConversationService._validate_scope_key(scope_key)
        collection = metadata.get(collection_key)
        if not isinstance(collection, dict):
            return None
        return collection.get(scope_key)

    @staticmethod
    async def create_conversation(
        owner_user_id: str | None = None,
        title: str | None = None,
        agent_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        origin_type: str = "user_chat",
        origin_id: str | None = None,
        origin_metadata: dict[str, Any] | None = None,
        scope_partition_key: str | None = None,
        access_grants: Sequence[ConversationGrantData | Mapping[str, Any]] | None = None,
        context_refs: Sequence[ConversationContextRefData | Mapping[str, Any]] | None = None,
        automatic_title: bool = False,
    ) -> ConversationData:
        """Create a new conversation with a server-generated opaque id.

        Origin-based dedup lives in ``get_or_create_conversation_by_origin``.
        """
        if origin_type not in CONVERSATION_ORIGIN_TYPES:
            raise ValueError(f"Unsupported conversation origin_type: {origin_type}")
        now = utc_now_naive()
        conversation_id = f"conv_{uuid.uuid4().hex[:12]}"
        partition = scope_partition_key or current_runtime_scope_partition()
        from framework.services.conversation_title_store import (
            DEFAULT_TITLE,
            TITLE_STATE_KEY,
            TitleState,
            validate_title_metadata,
        )

        validate_title_metadata(metadata)
        conversation_metadata = dict(json_object_arg(metadata, "metadata"))
        conversation_metadata[TITLE_STATE_KEY] = TitleState(
            mode="auto" if automatic_title or title is None or title == DEFAULT_TITLE else "manual",
        ).model_dump()
        conversation = ConversationData(
            id=conversation_id,
            owner_user_id=owner_user_id,
            title=title or "New Conversation",
            agent_id=agent_id,
            metadata=conversation_metadata,
            origin_type=origin_type,
            origin_id=origin_id,
            origin_metadata=origin_metadata,
            scope_partition_key=partition,
            creation_scope=current_runtime_creation_scope(get_current_tenant(), partition),
            created_at=now,
            updated_at=now,
            is_active=True,
            access_grants=ConversationService._build_access_grant_rows(conversation_id, access_grants),
            context_refs=ConversationService._build_context_ref_rows(conversation_id, context_refs),
        )
        validate_goal_metadata_update(metadata)
        db = await get_database()
        return await db.create_conversation(conversation)

    @staticmethod
    def _build_access_grant_rows(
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

    @staticmethod
    def _build_context_ref_rows(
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

    @staticmethod
    async def find_conversation_by_origin(
        *,
        owner_user_id: str,
        origin_type: str,
        origin_id: str,
    ) -> ConversationData | None:
        """Read an origin-keyed conversation without creating or updating it."""
        if origin_type not in CONVERSATION_ORIGIN_TYPES:
            raise ValueError(f"Unsupported conversation origin_type: {origin_type}")
        db = await get_database()
        return await db.find_conversation_by_origin(
            owner_user_id=owner_user_id,
            origin_type=origin_type,
            origin_id=origin_id,
            scope_partition_key=current_runtime_scope_partition(),
        )

    @staticmethod
    async def get_or_create_conversation_by_origin(
        *,
        owner_user_id: str,
        origin_type: str,
        origin_id: str | None,
        title: str | None = None,
        agent_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        origin_metadata: dict[str, Any] | None = None,
        access_grants: Sequence[ConversationGrantData | Mapping[str, Any]] | None = None,
        context_refs: Sequence[ConversationContextRefData | Mapping[str, Any]] | None = None,
    ) -> tuple[ConversationData, bool]:
        """Look up an existing conversation by ``(owner_user_id, origin_type, origin_id)`` or create one."""
        if origin_type not in CONVERSATION_ORIGIN_TYPES:
            raise ValueError(f"Unsupported conversation origin_type: {origin_type}")
        if origin_id is not None:
            existing = await ConversationService.find_conversation_by_origin(
                owner_user_id=owner_user_id,
                origin_type=origin_type,
                origin_id=origin_id,
            )
            if existing is not None:
                return existing, False

        try:
            conv = await ConversationService.create_conversation(
                owner_user_id=owner_user_id,
                title=title,
                agent_id=agent_id,
                metadata=metadata,
                origin_type=origin_type,
                origin_id=origin_id,
                origin_metadata=origin_metadata,
                access_grants=access_grants,
                context_refs=context_refs,
            )
            return conv, True
        except IntegrityError:
            if origin_id is None:
                raise
            existing = await ConversationService.find_conversation_by_origin(
                owner_user_id=owner_user_id,
                origin_type=origin_type,
                origin_id=origin_id,
            )
            if existing is None:
                raise
            return existing, False

    @staticmethod
    async def get_conversation(
        conversation_id: str,
        user_id: str | None = None,
        *,
        visibility: ConversationReadVisibility | None = None,
    ) -> ConversationData | None:
        """Get a conversation by ID."""
        if visibility is not None:
            visibility.require_tenant(get_current_tenant())
        db = await get_database()
        return await db.get_conversation(
            conversation_id,
            user_id=user_id,
            scope_partition_key=None if visibility is not None else current_runtime_scope_partition(),
            **({"scope_partition_keys": visibility.scope_partition_keys} if visibility is not None else {}),
        )

    @staticmethod
    async def update_conversation(
        conversation_id: str,
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
        is_active: bool | None = None,
        agent_id: str | None = None,
        return_updated: bool = True,
    ) -> ConversationData | None:
        """Update a conversation.

        Metadata updates are merged atomically using a JSONB || expression rather
        than a read-modify-write, eliminating the extra round-trip and the race
        condition where concurrent callers could silently overwrite each other's keys.
        """
        validate_goal_metadata_update(metadata)
        from framework.services.conversation_title_store import validate_title_metadata

        validate_title_metadata(metadata)
        db = await get_database()

        # Apply non-metadata fields via ORM update
        scalar_updates: dict[str, Any] = {}
        if title is not None:
            scalar_updates["title"] = title
        if is_active is not None:
            scalar_updates["is_active"] = is_active
        if agent_id is not None:
            scalar_updates["agent_id"] = agent_id

        # Merge metadata atomically (no pre-read required)
        if metadata is not None:
            await db.merge_conversation_metadata(conversation_id, metadata)

        if scalar_updates:
            return await db.update_conversation(conversation_id, scalar_updates)

        if not return_updated:
            return None

        # metadata-only update: fetch and return the current state
        return await ConversationService.get_conversation(conversation_id)

    @staticmethod
    async def update_agent_lab_auto_if_current(
        conversation_id: str,
        expected_auto: dict[str, Any],
        next_auto: dict[str, Any],
    ) -> ConversationData | None:
        db = await get_database()
        return await db.update_agent_lab_auto_if_current(conversation_id, expected_auto, next_auto)

    @staticmethod
    async def commit_agent_lab_recommendation_approval(
        *,
        session_id: str,
        owner_user_id: str,
        agent_id: str,
        child_id: str,
        child_title: str,
        child_origin_id: str,
        child_metadata: dict[str, Any],
        session_metadata: dict[str, Any],
        expected_agent_lab_metadata: dict[str, Any],
        message_id: str,
        message_responses: list[dict[str, Any]],
    ) -> tuple[ConversationData, ConversationData] | None:
        db = await get_database()
        return await db.commit_agent_lab_recommendation_approval(
            session_id=session_id,
            owner_user_id=owner_user_id,
            agent_id=agent_id,
            child_id=child_id,
            child_title=child_title,
            child_origin_id=child_origin_id,
            child_metadata=child_metadata,
            session_metadata=session_metadata,
            expected_agent_lab_metadata=expected_agent_lab_metadata,
            message_id=message_id,
            message_responses=message_responses,
        )

    @staticmethod
    async def list_conversations(
        user_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        agent_id: str | None = None,
        origin_type: str | None = None,
        metadata_key: str | None = None,
        metadata_contains: dict[str, Any] | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_status: str | None = None,
        attention_user_id: str | None = None,
        access_level: str | None = None,
        unread: bool | None = None,
        viewer_user_id: str | None = None,
        owner_user_id: str | None = None,
        owner_user_ids: Sequence[str] | None = None,
        feedback: str | None = None,
        topic_id: str | None = None,
        created_from: date | None = None,
        created_before: date | None = None,
        *,
        session: AsyncSession | None = None,
        visibility: ConversationReadVisibility | None = None,
    ) -> list[ConversationData]:
        """List conversations with pagination."""
        if visibility is not None:
            visibility.require_tenant(get_current_tenant())
        validate_conversation_origin_type_filter(origin_type)
        validate_conversation_origin_type_filter(exclude_origin_type, field_name="exclude_origin_type")
        _validate_conversation_metadata_key_filter(metadata_key)
        _validate_conversation_metadata_contains_filter(metadata_contains)
        owner_user_id = _validate_conversation_owner_filter(owner_user_id)
        owner_user_ids = _validate_conversation_owner_ids_filter(owner_user_ids)
        if owner_user_id is not None and owner_user_ids is not None:
            raise ValueError("Use either owner_user_id or owner_user_ids, not both")
        feedback = _validate_conversation_feedback_filter(feedback)
        if attention_status is not None and attention_status not in CONVERSATION_ATTENTION_STATUSES:
            raise ValueError(f"Unsupported conversation attention status: {attention_status}")
        resolved_attention_user_id = attention_user_id if attention_user_id is not None else user_id
        resolved_viewer_user_id = viewer_user_id if viewer_user_id is not None else user_id
        _validate_conversation_attention_viewer_scope(
            attention_user_id=resolved_attention_user_id,
            viewer_user_id=resolved_viewer_user_id,
        )
        _validate_conversation_list_read_filters(
            access_level=access_level,
            unread=unread,
            viewer_user_id=resolved_viewer_user_id,
        )
        db = await get_database()
        list_kwargs = {
            "user_id": user_id,
            "owner_user_id": owner_user_id,
            "limit": limit,
            "offset": offset,
            "agent_id": agent_id,
            "feedback": feedback,
            "origin_type": origin_type,
            "metadata_key": metadata_key,
            "metadata_contains": metadata_contains,
            "context_ref_filter": context_ref_filter,
            "exclude_origin_type": exclude_origin_type,
            "attention_status": attention_status,
            "attention_user_id": resolved_attention_user_id,
            "access_level": access_level,
            "unread": unread,
            "viewer_user_id": resolved_viewer_user_id,
            "scope_partition_key": None if visibility is not None else current_runtime_scope_partition(),
        }
        if visibility is not None:
            list_kwargs["scope_partition_keys"] = visibility.scope_partition_keys
        if owner_user_ids is not None:
            list_kwargs["owner_user_ids"] = owner_user_ids
        if topic_id is not None:
            list_kwargs["topic_id"] = topic_id
        if created_from is not None:
            list_kwargs["created_from"] = created_from
        if created_before is not None:
            list_kwargs["created_before"] = created_before
        if session is not None:
            list_kwargs["session"] = session
        return await db.list_conversations(**list_kwargs)

    @staticmethod
    async def list_conversation_page(
        *,
        filters: ConversationPageFilters,
        limit: int = 50,
        after: ConversationPagePosition | None = None,
        visibility: ConversationReadVisibility | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationPage:
        """Read within selected visibility or the existing runtime boundary.

        An unbound tenant admin has no partition. Missing selection must not
        discard a signed runtime session's enforced account partition.
        """
        if visibility is not None:
            visibility.require_tenant(get_current_tenant())
            partition_keys = visibility.scope_partition_keys
        else:
            partition = current_runtime_scope_partition()
            partition_keys = None if partition is None else (partition,)
        validate_conversation_origin_type_filter(filters.origin_type)
        validate_conversation_origin_type_filter(filters.exclude_origin_type, field_name="exclude_origin_type")
        _validate_conversation_owner_filter(filters.owner_user_id)
        _validate_conversation_owner_ids_filter(filters.owner_user_ids)
        if filters.owner_user_id is not None and filters.owner_user_ids is not None:
            raise ValueError("Use either owner_user_id or owner_user_ids, not both")
        _validate_conversation_feedback_filter(filters.feedback)
        _validate_conversation_attention_viewer_scope(
            attention_user_id=filters.attention_user_id, viewer_user_id=filters.viewer_user_id
        )
        _validate_conversation_list_read_filters(
            access_level=filters.access_level, unread=filters.unread, viewer_user_id=filters.viewer_user_id
        )
        db = await get_database()
        return await db.list_conversation_page(
            filters=filters, limit=limit, after=after, partition_keys=partition_keys, session=session
        )

    @staticmethod
    async def count_conversations(
        user_id: str | None = None,
        agent_id: str | None = None,
        origin_type: str | None = None,
        metadata_key: str | None = None,
        metadata_contains: dict[str, Any] | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_status: str | None = None,
        attention_user_id: str | None = None,
        access_level: str | None = None,
        unread: bool | None = None,
        viewer_user_id: str | None = None,
        owner_user_id: str | None = None,
        owner_user_ids: Sequence[str] | None = None,
        feedback: str | None = None,
        topic_id: str | None = None,
        created_from: date | None = None,
        created_before: date | None = None,
        *,
        session: AsyncSession | None = None,
        visibility: ConversationReadVisibility | None = None,
    ) -> int:
        """Count conversations matching list_conversations filters."""
        if visibility is not None:
            visibility.require_tenant(get_current_tenant())
        validate_conversation_origin_type_filter(origin_type)
        validate_conversation_origin_type_filter(exclude_origin_type, field_name="exclude_origin_type")
        _validate_conversation_metadata_key_filter(metadata_key)
        _validate_conversation_metadata_contains_filter(metadata_contains)
        owner_user_id = _validate_conversation_owner_filter(owner_user_id)
        owner_user_ids = _validate_conversation_owner_ids_filter(owner_user_ids)
        if owner_user_id is not None and owner_user_ids is not None:
            raise ValueError("Use either owner_user_id or owner_user_ids, not both")
        feedback = _validate_conversation_feedback_filter(feedback)
        if attention_status is not None and attention_status not in CONVERSATION_ATTENTION_STATUSES:
            raise ValueError(f"Unsupported conversation attention status: {attention_status}")
        resolved_attention_user_id = attention_user_id if attention_user_id is not None else user_id
        resolved_viewer_user_id = viewer_user_id if viewer_user_id is not None else user_id
        _validate_conversation_attention_viewer_scope(
            attention_user_id=resolved_attention_user_id,
            viewer_user_id=resolved_viewer_user_id,
        )
        _validate_conversation_list_read_filters(
            access_level=access_level,
            unread=unread,
            viewer_user_id=resolved_viewer_user_id,
        )
        db = await get_database()
        count_kwargs = {
            "user_id": user_id,
            "owner_user_id": owner_user_id,
            "agent_id": agent_id,
            "feedback": feedback,
            "origin_type": origin_type,
            "metadata_key": metadata_key,
            "metadata_contains": metadata_contains,
            "context_ref_filter": context_ref_filter,
            "exclude_origin_type": exclude_origin_type,
            "attention_status": attention_status,
            "attention_user_id": resolved_attention_user_id,
            "access_level": access_level,
            "unread": unread,
            "viewer_user_id": resolved_viewer_user_id,
            "scope_partition_key": None if visibility is not None else current_runtime_scope_partition(),
        }
        if visibility is not None:
            count_kwargs["scope_partition_keys"] = visibility.scope_partition_keys
        if owner_user_ids is not None:
            count_kwargs["owner_user_ids"] = owner_user_ids
        if topic_id is not None:
            count_kwargs["topic_id"] = topic_id
        if created_from is not None:
            count_kwargs["created_from"] = created_from
        if created_before is not None:
            count_kwargs["created_before"] = created_before
        if session is not None:
            count_kwargs["session"] = session
        return await db.count_conversations(**count_kwargs)

    @staticmethod
    async def count_conversation_inbox(
        user_id: str | None = None,
        agent_id: str | None = None,
        origin_type: str | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_user_id: str | None = None,
        access_level: str | None = None,
        unread: bool | None = None,
        viewer_user_id: str | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> ConversationInboxCountsData:
        """Count conversation inbox badge buckets in one database query."""
        validate_conversation_origin_type_filter(origin_type)
        validate_conversation_origin_type_filter(exclude_origin_type, field_name="exclude_origin_type")
        resolved_attention_user_id = attention_user_id if attention_user_id is not None else user_id
        resolved_viewer_user_id = viewer_user_id if viewer_user_id is not None else user_id
        if resolved_viewer_user_id is None:
            raise ValueError("conversation inbox counts require a viewer user id")
        _validate_conversation_attention_viewer_scope(
            attention_user_id=resolved_attention_user_id,
            viewer_user_id=resolved_viewer_user_id,
        )
        _validate_conversation_list_read_filters(
            access_level=access_level,
            unread=unread,
            viewer_user_id=resolved_viewer_user_id,
        )
        db = await get_database()
        return await db.count_conversation_inbox(
            user_id=user_id,
            agent_id=agent_id,
            origin_type=origin_type,
            context_ref_filter=context_ref_filter,
            exclude_origin_type=exclude_origin_type,
            attention_user_id=resolved_attention_user_id,
            access_level=access_level,
            unread=unread,
            viewer_user_id=resolved_viewer_user_id,
            allow_tenant_scope=user_id is None,
            scope_partition_key=current_runtime_scope_partition(),
            **({"session": session} if session is not None else {}),
        )

    @staticmethod
    def _agent_lab_candidate_conversation_ids(conversation: ConversationData | None) -> list[str]:
        if conversation is None or conversation.origin_type != AGENT_LAB_ORIGIN_TYPE:
            return []
        metadata = conversation.metadata if isinstance(conversation.metadata, Mapping) else {}
        payload = metadata.get(AGENT_LAB_METADATA_KEY)
        if not isinstance(payload, Mapping):
            return []
        if AGENT_LAB_CANDIDATES_KEY not in payload:
            return []
        raw_candidates = payload.get(AGENT_LAB_CANDIDATES_KEY)
        if not isinstance(raw_candidates, list):
            raise ValueError("Agent Lab experiment candidates metadata must be a list")
        candidate_conversation_ids: list[str] = []
        seen: set[str] = set()
        for candidate in raw_candidates:
            if not isinstance(candidate, Mapping):
                raise ValueError("Agent Lab experiment candidate metadata must be an object")
            candidate_conversation_id = candidate.get(AGENT_LAB_CONVERSATION_ID_KEY)
            if not isinstance(candidate_conversation_id, str) or not candidate_conversation_id:
                raise ValueError("Agent Lab experiment candidate conversation_id must be a non-empty string")
            if candidate_conversation_id == conversation.id:
                raise ValueError("Agent Lab experiment candidate cannot reference its parent conversation")
            if candidate_conversation_id in seen:
                raise ValueError(
                    f"Agent Lab experiment references candidate conversation '{candidate_conversation_id}' twice"
                )
            seen.add(candidate_conversation_id)
            candidate_conversation_ids.append(candidate_conversation_id)
        return candidate_conversation_ids

    @staticmethod
    async def delete_conversation(conversation_id: str) -> bool:
        """Delete a conversation and all related data."""
        from framework.agents.history_rebuilder import invalidate_history_caches
        from framework.tools.result_cache import get_result_cache

        db = await get_database()
        conversation = await db.get_conversation(conversation_id)
        result_cache = get_result_cache()
        for candidate_conversation_id in ConversationService._agent_lab_candidate_conversation_ids(conversation):
            await result_cache.clear_conversation(candidate_conversation_id)
            await invalidate_history_caches(candidate_conversation_id)
            await db.delete_conversation(candidate_conversation_id)
        await result_cache.clear_conversation(conversation_id)
        await invalidate_history_caches(conversation_id)
        return await db.delete_conversation(conversation_id)

    @staticmethod
    async def list_grants(conversation_id: str) -> list[ConversationGrantData]:
        """List active access grants for a conversation."""
        db = await get_database()
        return await db.list_conversation_grants(conversation_id)

    @staticmethod
    async def upsert_grant(
        *,
        conversation_id: str,
        grantee_type: str,
        grantee_id: str,
        access_level: str,
        grant_source: str | None = None,
        granted_by_user_id: str | None = None,
    ) -> ConversationGrantData:
        """Create or update an active access grant."""
        db = await get_database()
        return await db.upsert_conversation_grant(
            ConversationGrantData(
                conversation_id=conversation_id,
                grantee_type=grantee_type,
                grantee_id=grantee_id,
                access_level=access_level,
                grant_source=grant_source,
                granted_by_user_id=granted_by_user_id,
            )
        )

    @staticmethod
    async def revoke_grant(conversation_id: str, grant_id: str) -> bool:
        """Soft-revoke an active conversation access grant."""
        db = await get_database()
        return await db.revoke_conversation_grant(conversation_id, grant_id)

    @staticmethod
    async def sync_managed_access_grants(
        *,
        conversation_id: str,
        access_grants: Sequence[ConversationGrantData | Mapping[str, Any]] | None,
        managed_sources: frozenset[str],
    ) -> None:
        """Make managed visibility/share grants match the latest boundary policy.

        Owner grants and direct shares are user-controlled, so this only
        reconciles rows whose source belongs to the API-managed access policy.
        """
        managed_source_set = {
            source
            for source in (validate_conversation_grant_source(source) for source in managed_sources)
            if source is not None
        }
        if not managed_source_set:
            return

        desired: dict[tuple[str, str], ConversationGrantData] = {}
        for grant in ConversationService._build_access_grant_rows(conversation_id, access_grants):
            grant_source = validate_conversation_grant_source(grant.grant_source)
            if grant_source not in managed_source_set:
                continue
            grantee_type, grantee_id, access_level = validate_conversation_grant_values(
                grant.grantee_type,
                grant.grantee_id,
                grant.access_level,
            )
            grant_key = (grantee_type, grantee_id)
            current = desired.get(grant_key)
            if (
                current
                and CONVERSATION_GRANT_ACCESS_ORDER[current.access_level]
                >= CONVERSATION_GRANT_ACCESS_ORDER[access_level]
            ):
                continue
            desired[grant_key] = grant.model_copy(
                update={
                    "conversation_id": conversation_id,
                    "grantee_type": grantee_type,
                    "grantee_id": grantee_id,
                    "access_level": access_level,
                    "grant_source": grant_source,
                }
            )

        db = await get_database()
        await db.reconcile_managed_conversation_grants(
            conversation_id,
            list(desired.values()),
            managed_sources=managed_source_set,
        )

    @staticmethod
    async def sync_context_refs(
        *,
        conversation_id: str,
        context_refs: Sequence[ConversationContextRefData | Mapping[str, Any]] | None,
    ) -> None:
        """Make context refs on an existing origin-deduped conversation match the provided set."""
        refs = ConversationService._build_context_ref_rows(conversation_id, context_refs)
        db = await get_database()
        await db.replace_conversation_context_refs(conversation_id, refs)

    @staticmethod
    async def mark_read(conversation_id: str, user_id: str) -> datetime | None:
        """Mark a conversation as read by ``user_id`` (now()).

        Returns the new ``last_read_at`` timestamp, or ``None`` if the
        conversation is missing or not accessible to the caller. The endpoint
        layer maps ``None`` to a 404.
        """
        db = await get_database()
        return await db.mark_conversation_read(
            conversation_id,
            user_id,
            scope_partition_key=current_runtime_scope_partition(),
        )

    @staticmethod
    async def search_conversations(
        query: str,
        limit: int = 20,
        user_id: str | None = None,
        agent_id: str | None = None,
        attention_user_id: str | None = None,
        exclude_origin_type: str | None = None,
        min_score: float = 0.0,
    ) -> list[ConversationData]:
        """Search conversations by content (PG FTS-ranked).

        When ``agent_id`` is provided, results are restricted to conversations
        whose ``agent_id`` column matches. Callers driving per-agent memory
        retrieval should always pass it so a sub-agent cannot read another
        agent's conversation history. ``min_score`` is the part-level
        ``ts_rank`` threshold; title-only matches bypass it.
        """
        resolved_attention_user_id = attention_user_id if attention_user_id is not None else user_id
        db = await get_database()
        return await db.search_conversations(
            query,
            limit,
            user_id=user_id,
            agent_id=agent_id,
            exclude_origin_type=exclude_origin_type,
            attention_user_id=resolved_attention_user_id,
            min_score=min_score,
            scope_partition_key=current_runtime_scope_partition(),
        )

    @staticmethod
    async def search_conversations_for_recall(
        query: str,
        *,
        user_id: str,
        agent_id: str | None,
        limit: int = 5,
        min_score: float = 0.0,
        exclude_origin_type: str | None = None,
        exclude_conversation_id: str | None = None,
        conversation_id: str | None = None,
        parent_call_id: str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
    ) -> list[ConversationRecallMatch]:
        """FTS-rank conversations for the recall tool layer.

        Past recall returns one best anchor per conversation. Exact
        current-chat recall may return several part anchors from its one
        conversation so separated matching turns are not discarded.
        """
        if (agent_id is None) == (conversation_id is None):
            raise ValueError("search_conversations_for_recall requires exactly one of agent_id or conversation_id")
        if conversation_id is not None and exclude_conversation_id is not None:
            raise ValueError("exclude_conversation_id cannot be combined with exact conversation_id scope")
        if parent_call_id is not None and conversation_id is None:
            raise ValueError("parent_call_id requires exact conversation_id scope")
        db = await get_database()
        return await db.search_conversations_for_recall(
            query,
            user_id=user_id,
            agent_id=agent_id,
            limit=limit,
            min_score=min_score,
            exclude_origin_type=exclude_origin_type,
            exclude_conversation_id=exclude_conversation_id,
            conversation_id=conversation_id,
            parent_call_id=parent_call_id,
            started_after=started_after,
            started_before=started_before,
            scope_partition_key=current_runtime_scope_partition(),
        )

    @staticmethod
    async def get_attention_status(conversation_id: str, user_id: str | None = None) -> str | None:
        """Return the priority active attention marker for one conversation."""
        db = await get_database()
        statuses = await db.conversation_attention_statuses([conversation_id], user_id=user_id)
        return statuses.get(conversation_id)

    @staticmethod
    async def reserve_conversation_part_seq_block(
        conversation_id: str,
        block_size: int | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        """Reserve a contiguous seq block; a supplied transaction remains caller-owned."""
        db = await get_database()
        size = ConversationService.DEFAULT_SEQ_BLOCK_SIZE if block_size is None else block_size
        return await db.reserve_conversation_part_seq_block(conversation_id, size, session=session)

    # ── conversation_runs lifecycle methods ──

    @staticmethod
    async def create_run(
        *,
        conversation_id: str,
        message_id: str | None = None,
        root_call_id: str | None = None,
        user_id: str,
        status: str = "running",
        metadata: dict[str, Any] | None = None,
        run_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationRunData:
        """Create a root execution lifecycle row for a conversation turn.

        ``session`` writes the row in the caller's transaction; the caller then
        owns the commit and the stream wake that follows it.
        """
        ConversationService._validate_run_status(status)
        from framework.services.response_write_fences import PRIVATE_WRITER_METADATA_KEYS

        metadata_value = json_object_arg(metadata, "metadata")
        if PRIVATE_WRITER_METADATA_KEYS.intersection(metadata_value):
            raise ValueError("Writer authority metadata is server-owned")
        now = utc_now_naive()
        db = await get_database()
        return await db.create_conversation_run(
            ConversationRunData(
                id=run_id or f"run_{uuid.uuid4().hex[:12]}",
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=root_call_id,
                user_id=user_id,
                status=status,
                started_at=now,
                updated_at=now,
                metadata=metadata_value,
            ),
            session=session,
        )

    @staticmethod
    async def get_run(run_id: str) -> ConversationRunData | None:
        """Get a conversation run by ID."""
        db = await get_database()
        return await db.get_conversation_run(run_id)

    @staticmethod
    async def has_active_foreground_run(conversation_id: str) -> bool:
        db = await get_database()
        return await db.has_active_foreground_conversation_run(conversation_id)

    @staticmethod
    async def get_run_by_root_call_id(root_call_id: str) -> ConversationRunData | None:
        """Lookup the conversation run whose ``root_call_id`` matches."""
        db = await get_database()
        return await db.get_conversation_run_by_root_call_id(root_call_id)

    @staticmethod
    async def record_run_guardrail_evaluation(
        run_id: str,
        evaluation_key: str,
        payload: dict[str, Any],
    ) -> None:
        """Atomically persist one guardrail outcome without losing peer audits."""
        if not evaluation_key or evaluation_key != evaluation_key.strip():
            raise ValueError("evaluation_key must be a non-empty canonical string")
        db = await get_database()
        await db.record_conversation_run_guardrail_evaluation(
            run_id,
            evaluation_key,
            json_object_arg(payload, "payload"),
        )

    @staticmethod
    async def refresh_run_activity(run_id: str) -> ConversationRunData | None:
        """Refresh a run's ``updated_at`` freshness signal."""
        db = await get_database()
        return await db.refresh_conversation_run_activity(run_id)

    @staticmethod
    async def finalize_run(
        run_id: str,
        *,
        status: str,
        error_info: dict[str, Any] | None = None,
        consume_receipt_seqs: frozenset[int] = frozenset(),
    ) -> ConversationRunData | None:
        """Persist the first terminal outcome for an open run.

        ``consume_receipt_seqs`` are child-notice receipts consumed in the same transaction.
        """
        ConversationService._validate_run_status(status)
        if status not in CONVERSATION_RUN_TERMINAL_STATUSES:
            raise ValueError(f"Conversation run final status must be terminal: {status!r}")
        db = await get_database()
        settled = await db.finalize_conversation_run_if_open(
            run_id, status=status, error_info=error_info, consume_receipt_seqs=consume_receipt_seqs
        )
        await _notify_run_terminal(settled)
        return settled

    @staticmethod
    async def reap_orphaned_run(run: ConversationRunData) -> ConversationRunData | None:
        """Fail one in-flight run that no live root-turn owner can still settle.

        Takeover, admission and stream stale detection all settle through this
        targeted path; ``sweep_orphaned_runs`` applies the same predicate in bulk.
        """
        from framework.services.conversation_root_turn_service import detached_root_turn

        db = await get_database()
        with detached_root_turn():
            settled = await db.fail_orphaned_conversation_run(
                run.id,
                expected_status=run.status,
                expected_updated_at=run.updated_at,
                stale_before=utc_now_naive() - STALE_CONVERSATION_RUN_AFTER,
                error_info=dict(ORPHANED_RUN_ERROR_INFO),
            )
            await _notify_run_terminal(settled)
        return settled

    @staticmethod
    async def reap_orphaned_runs(conversation_id: str) -> list[ConversationRunData]:
        """Reap every orphaned in-flight run on a conversation."""
        runs = await ConversationService.list_runs(
            conversation_id,
            statuses=tuple(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
            limit=None,
        )
        reaped: list[ConversationRunData] = []
        for run in runs:
            settled = await ConversationService.reap_orphaned_run(run)
            if settled is not None:
                reaped.append(settled)
        return reaped

    @staticmethod
    async def sweep_orphaned_runs(*, limit: int = ORPHANED_RUN_SWEEP_LIMIT) -> list[str]:
        """Fail orphaned in-flight runs for the current tenant; return woken conversations.

        Lazy recovery only heals a run when something happens to read it, which
        leaves runs belonging to unattended conversations wedged indefinitely.
        This is the unconditional sweep over the same orphan predicate as
        ``reap_orphaned_run``: stopped heartbeating and no live root-turn owner.

        Bounded per pass so one tenant with a large backlog cannot monopolise a
        sweep; the remainder is picked up on the next tick.
        """
        if limit <= 0:
            raise ValueError("limit must be > 0")
        db = await get_database()
        return await db.fail_orphaned_conversation_runs(
            stale_before=utc_now_naive() - STALE_CONVERSATION_RUN_AFTER,
            error_info=dict(ORPHANED_RUN_ERROR_INFO),
            limit=limit,
        )

    @staticmethod
    async def update_guardrail_evaluation_if_status(
        run_id: str,
        *,
        evaluation_key: str,
        expected_status: GuardrailEvaluationStatus,
        evaluation_updates: dict[str, Any],
    ) -> ConversationRunData | None:
        """Atomically merge a transition into one keyed guardrail evaluation when its durable status matches."""
        updates = json_object_arg(evaluation_updates, "evaluation_updates")
        db = await get_database()
        return await db.update_conversation_run_guardrail_evaluation_if_status(
            run_id,
            evaluation_key=evaluation_key,
            expected_status=expected_status,
            evaluation_updates=updates,
        )

    @staticmethod
    async def list_runs(
        conversation_id: str,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        message_id: str | None = None,
        message_ids: Sequence[str] | None = None,
        limit: int | None = 50,
        offset: int = 0,
    ) -> list[ConversationRunData]:
        """List conversation runs, newest first."""
        if status is not None and statuses is not None:
            raise ValueError("Pass either status or statuses, not both")
        if message_id is not None and message_ids is not None:
            raise ValueError("Pass either message_id or message_ids, not both")
        if status is not None:
            ConversationService._validate_run_status(status)
        statuses_tuple: tuple[str, ...] | None = None
        if statuses is not None:
            statuses_tuple = tuple(statuses)
            if not statuses_tuple:
                return []
            for candidate in statuses_tuple:
                ConversationService._validate_run_status(candidate)
        message_ids_tuple = tuple(message_ids) if message_ids is not None else None
        if message_ids_tuple == ():
            return []
        db = await get_database()
        return await db.list_conversation_runs(
            conversation_id,
            status=status,
            statuses=statuses_tuple,
            message_id=message_id,
            message_ids=message_ids_tuple,
            limit=limit,
            offset=offset,
        )

    @staticmethod
    async def count_runs(
        conversation_id: str,
        *,
        status: str | None = None,
    ) -> int:
        """Count conversation runs matching the same filters as ``list_runs``."""
        if status is not None:
            ConversationService._validate_run_status(status)
        db = await get_database()
        return await db.count_conversation_runs(conversation_id, status=status)

    @staticmethod
    async def count_goal_background_turns(
        conversation_id: str,
        *,
        since: datetime,
        exclude_root_call_id: str,
    ) -> GoalBackgroundTurnCountsData:
        """Count prior hidden goal runs for rolling and lifetime budgets."""
        db = await get_database()
        return await db.count_goal_background_turns(
            conversation_id,
            since=since,
            exclude_root_call_id=exclude_root_call_id,
        )

    @staticmethod
    async def list_all_runs(
        *,
        status: str | None = None,
        since: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ConversationRunData]:
        """List runs across tenant conversations."""
        if status is not None:
            ConversationService._validate_run_status(status)
        db = await get_database()
        return await db.list_all_conversation_runs(status=status, since=since, limit=limit, offset=offset)

    @staticmethod
    async def count_all_runs(
        *,
        status: str | None = None,
        since: datetime | None = None,
    ) -> int:
        """Count runs across tenant conversations."""
        if status is not None:
            ConversationService._validate_run_status(status)
        db = await get_database()
        return await db.count_all_conversation_runs(status=status, since=since)

    @staticmethod
    def _validate_run_status(status: str) -> None:
        if status not in CONVERSATION_RUN_STATUSES:
            raise ValueError(f"Unsupported conversation run status: {status}")

    # ── conversation_markers methods ──

    @staticmethod
    async def create_marker(
        *,
        conversation_id: str,
        kind: str,
        user_id: str | None = None,
        state: str = "active",
        source_type: str | None = None,
        source_id: str | None = None,
        value: dict[str, Any] | None = None,
        marker_id: str | None = None,
    ) -> ConversationMarkerData:
        """Create a filterable conversation marker."""
        ConversationService._validate_marker(kind=kind, state=state, source_type=source_type)
        marker_value = json_object_arg(value, "value")
        now = utc_now_naive()
        db = await get_database()
        return await db.create_conversation_marker(
            ConversationMarkerData(
                id=marker_id or f"cm_{uuid.uuid4().hex[:12]}",
                conversation_id=conversation_id,
                user_id=user_id,
                kind=kind,
                state=state,
                source_type=source_type,
                source_id=source_id,
                value=marker_value,
                created_at=now,
                updated_at=now,
            )
        )

    @staticmethod
    async def get_marker(marker_id: str) -> ConversationMarkerData | None:
        """Get a conversation marker by ID."""
        db = await get_database()
        return await db.get_conversation_marker(marker_id)

    @staticmethod
    async def update_marker(
        marker_id: str,
        *,
        kind: str | None = None,
        state: str | None = None,
        value: dict[str, Any] | None = None,
        resolved_at: datetime | None = None,
        clear_resolved_at: bool = False,
    ) -> ConversationMarkerData | None:
        """Update a conversation marker."""
        updates: dict[str, Any] = {}
        existing_kind = kind
        existing_state = state
        if kind is not None:
            updates["kind"] = kind
        if state is not None:
            updates["state"] = state
        if value is not None:
            updates["value"] = json_object_arg(value, "value")
        if resolved_at is not None:
            updates["resolved_at"] = resolved_at
        if clear_resolved_at:
            updates["resolved_at"] = None

        if existing_kind is not None or existing_state is not None:
            current = await ConversationService.get_marker(marker_id)
            if current is None:
                return None
            existing_kind = existing_kind or current.kind
            existing_state = existing_state or current.state
            ConversationService._validate_marker(
                kind=existing_kind,
                state=existing_state,
            )

        if not updates:
            return await ConversationService.get_marker(marker_id)
        db = await get_database()
        return await db.update_conversation_marker(marker_id, updates)

    @staticmethod
    async def resolve_marker(marker_id: str) -> ConversationMarkerData | None:
        """Resolve a conversation marker."""
        db = await get_database()
        return await db.resolve_conversation_marker(marker_id)

    @staticmethod
    async def resolve_attention_markers(
        *,
        conversation_id: str,
        user_id: str,
        marker_ids: Sequence[str],
    ) -> list[ConversationMarkerData] | None:
        """Validate and resolve an attention-marker batch atomically."""
        db = await get_database()
        return await db.resolve_conversation_attention_markers(
            conversation_id=conversation_id,
            user_id=user_id,
            marker_ids=marker_ids,
        )

    @staticmethod
    async def project_marker_and_run_status(
        *,
        marker_id: str,
        conversation_id: str,
        kind: str,
        marker_state: str,
        run_id: str | None = None,
        user_id: str | None = None,
        source_type: str | None = None,
        source_id: str | None = None,
        value: dict[str, Any] | None = None,
    ) -> None:
        """Project an interaction marker and run status in one database write."""
        ConversationService._validate_marker(
            kind=kind,
            state=marker_state,
            source_type=source_type,
        )
        now = utc_now_naive()
        db = await get_database()
        if marker_state == "active":
            marker_value = json_object_arg(value, "value")
            stmt = text(
                """
                WITH marker_write AS (
                    INSERT INTO conversation_markers (
                        id,
                        conversation_id,
                        user_id,
                        kind,
                        state,
                        source_type,
                        source_id,
                        value,
                        created_at,
                        updated_at,
                        resolved_at
                    )
                    VALUES (
                        :marker_id,
                        :conversation_id,
                        :user_id,
                        :kind,
                        'active',
                        :source_type,
                        :source_id,
                        CAST(:value_json AS jsonb),
                        :now,
                        :now,
                        NULL
                    )
                    ON CONFLICT (id) DO UPDATE SET
                        conversation_id = EXCLUDED.conversation_id,
                        user_id = EXCLUDED.user_id,
                        kind = EXCLUDED.kind,
                        state = 'active',
                        source_type = EXCLUDED.source_type,
                        source_id = EXCLUDED.source_id,
                        value = EXCLUDED.value,
                        updated_at = EXCLUDED.updated_at,
                        resolved_at = NULL
                    WHERE conversation_markers.conversation_id = EXCLUDED.conversation_id
                      AND conversation_markers.kind = EXCLUDED.kind
                      AND (
                          conversation_markers.user_id IS DISTINCT FROM EXCLUDED.user_id
                          OR conversation_markers.state IS DISTINCT FROM 'active'
                          OR conversation_markers.source_type IS DISTINCT FROM EXCLUDED.source_type
                          OR conversation_markers.source_id IS DISTINCT FROM EXCLUDED.source_id
                          OR conversation_markers.value IS DISTINCT FROM EXCLUDED.value
                          OR conversation_markers.resolved_at IS NOT NULL
                      )
                    RETURNING id
                ),
                run_write AS (
                    UPDATE conversation_runs
                    SET status = 'waiting_for_user',
                        updated_at = :now
                    WHERE CAST(:run_id AS text) IS NOT NULL
                      AND id = CAST(:run_id AS text)
                      AND conversation_id = :conversation_id
                      AND status = 'running'
                    RETURNING id
                )
                SELECT
                    (SELECT count(*) FROM marker_write) AS marker_count,
                    (SELECT count(*) FROM run_write) AS run_count
                """
            )
            params = {
                "marker_id": marker_id,
                "conversation_id": conversation_id,
                "user_id": user_id,
                "kind": kind,
                "source_type": source_type,
                "source_id": source_id,
                "value_json": json.dumps(marker_value),
                "now": now,
                "run_id": run_id,
            }
        elif marker_state == "resolved":
            stmt = text(
                """
                WITH marker_write AS (
                    UPDATE conversation_markers
                    SET state = 'resolved',
                        resolved_at = :now,
                        updated_at = :now
                    WHERE id = :marker_id
                      AND conversation_id = :conversation_id
                      AND kind = :kind
                      AND (state <> 'resolved' OR resolved_at IS NULL)
                    RETURNING id
                ),
                run_write AS (
                    UPDATE conversation_runs
                    SET status = 'running',
                        updated_at = :now
                    WHERE CAST(:run_id AS text) IS NOT NULL
                      AND id = CAST(:run_id AS text)
                      AND conversation_id = :conversation_id
                      AND status = 'waiting_for_user'
                    RETURNING id
                )
                SELECT
                    (SELECT count(*) FROM marker_write) AS marker_count,
                    (SELECT count(*) FROM run_write) AS run_count
                """
            )
            params = {
                "marker_id": marker_id,
                "conversation_id": conversation_id,
                "kind": kind,
                "now": now,
                "run_id": run_id,
            }
        else:
            raise ValueError(f"Unsupported conversation marker state: {marker_state}")

        changed = True
        async with db.async_session_factory() as session:
            result = await session.execute(stmt, params)
            mappings = getattr(result, "mappings", None)
            if callable(mappings):
                row = mappings().one_or_none()
                if row is not None:
                    changed = bool(row["marker_count"] or row["run_count"])
            await session.commit()
        if changed:
            await notify_conversation_stream_changed(conversation_id)

    @staticmethod
    async def list_markers(
        conversation_id: str,
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
        limit: int | None = 100,
        offset: int = 0,
    ) -> list[ConversationMarkerData]:
        """List conversation markers."""
        if kind is not None and kind not in CONVERSATION_MARKER_KINDS:
            raise ValueError(f"Unsupported conversation marker kind: {kind}")
        if state is not None and state not in CONVERSATION_MARKER_STATES:
            raise ValueError(f"Unsupported conversation marker state: {state}")
        db = await get_database()
        return await db.list_conversation_markers(
            conversation_id,
            user_id=user_id,
            kind=kind,
            state=state,
            limit=limit,
            offset=offset,
        )

    @staticmethod
    async def list_markers_for_conversations(
        conversation_ids: Collection[str],
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
        limit_per_conversation: int | None = 100,
    ) -> list[ConversationMarkerData]:
        """List markers for multiple conversations in one tenant-scoped query."""
        if kind is not None and kind not in CONVERSATION_MARKER_KINDS:
            raise ValueError(f"Unsupported conversation marker kind: {kind}")
        if state is not None and state not in CONVERSATION_MARKER_STATES:
            raise ValueError(f"Unsupported conversation marker state: {state}")
        db = await get_database()
        return await db.list_conversation_markers_for_conversations(
            list(conversation_ids),
            user_id=user_id,
            kind=kind,
            state=state,
            limit_per_conversation=limit_per_conversation,
        )

    @staticmethod
    async def count_markers(
        conversation_id: str,
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
    ) -> int:
        """Count conversation markers matching the same filters as ``list_markers``."""
        if kind is not None and kind not in CONVERSATION_MARKER_KINDS:
            raise ValueError(f"Unsupported conversation marker kind: {kind}")
        if state is not None and state not in CONVERSATION_MARKER_STATES:
            raise ValueError(f"Unsupported conversation marker state: {state}")
        db = await get_database()
        return await db.count_conversation_markers(
            conversation_id,
            user_id=user_id,
            kind=kind,
            state=state,
        )

    @staticmethod
    def _validate_marker(
        *,
        kind: str,
        state: str,
        source_type: str | None = None,
    ) -> None:
        if kind not in CONVERSATION_MARKER_KINDS:
            raise ValueError(f"Unsupported conversation marker kind: {kind}")
        if state not in CONVERSATION_MARKER_STATES:
            raise ValueError(f"Unsupported conversation marker state: {state}")
        if source_type is not None and source_type not in CONVERSATION_MARKER_SOURCE_TYPES:
            raise ValueError(f"Unsupported conversation marker source_type: {source_type}")

    # ── conversation_parts read/write methods ──

    @staticmethod
    async def complete_admitted_user_message(
        *,
        conversation_id: str,
        message_id: str,
        seq: int,
        enrichment_data: dict[str, Any] | None,
        turn_input: dict[str, Any],
    ) -> None:
        """Enrich admitted human input under its turn's root-turn ownership."""
        extract_turn_input_content(turn_input)
        metadata = dict(json_object_arg(enrichment_data, "enrichment_data")) if enrichment_data is not None else {}
        metadata[TURN_INPUT_ENRICHMENT_KEY] = turn_input
        db = await get_database()
        async with db.async_session_factory() as session, session.begin():
            part = await db.get_conversation_part(message_id, conversation_id=conversation_id, session=session)
            if (
                part is None
                or part.part_type != "user"
                or part.parent_call_id is not None
                or part.seq != seq
                or part.replaced_at is not None
            ):
                raise ValueError("Admitted user message no longer matches its preparation")
            await db.update_conversation_part(message_id, {"enrichment_data": metadata}, session=session)
        await notify_conversation_stream_changed(conversation_id)

    @staticmethod
    async def add_user_message_part(
        conversation_id: str,
        content: str,
        seq: int,
        enrichment_data: dict[str, Any] | None = None,
        turn_input: dict[str, Any] | None = None,
        root_call_id: str | None = None,
        parent_call_id: str | None = None,
        part_id: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
        attachment_ids: Sequence[str] | None = None,
        started_at: datetime | None = None,
    ) -> ConversationPartData:
        """Add a user message part with optional replay input and attached files.

        ``started_at`` is the row's creation moment and becomes the turn's
        ``<sent_at/>`` anchor on every future rebuild. Agent-run callers pass
        ``eval_environment_now(...)`` so an eval-environment run stores its frozen
        reference moment, and its live and rebuilt anchors are the same value
        because they are the same stored column, not because two code paths agree.
        """
        persisted_enrichment_data = dict(enrichment_data) if isinstance(enrichment_data, dict) else {}
        if turn_input is not None:
            extract_turn_input_content(turn_input)
            persisted_enrichment_data[TURN_INPUT_ENRICHMENT_KEY] = turn_input
        if not persisted_enrichment_data:
            persisted_enrichment_data = None

        db = await get_database()
        part = ConversationPartData(
            id=part_id or f"up_{uuid.uuid4().hex[:12]}",
            conversation_id=conversation_id,
            part_type="user",
            seq=seq,
            content=content,
            enrichment_data=persisted_enrichment_data,
            root_call_id=root_call_id,
            parent_call_id=parent_call_id,
            extra_metadata=json_object_arg(extra_metadata, "extra_metadata"),
            started_at=started_at if started_at is not None else utc_now_naive(),
        )
        if attachment_ids:
            return await db.create_conversation_part_with_attachments(part, attachment_ids)
        return await db.create_conversation_part(part)

    @staticmethod
    async def add_parent_agent_message(
        *,
        runtime: "ToolRuntimeContext",
        task_id: str,
        conversation_id: str,
        content: str,
        parent_call_id: str,
        root_call_id: str | None,
        source_agent_name: str | None = None,
        message_mode: str,
        continue_after_reply: bool,
        started_at: datetime,
        part_id: str | None = None,
    ) -> ConversationPartData:
        """Admit parent input to the exact retained child under the actual current writer."""
        from framework.services.sub_agent_messaging_service import persist_parent_agent_message

        return await persist_parent_agent_message(
            runtime=runtime,
            task_id=task_id,
            conversation_id=conversation_id,
            content=content,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            source_agent_name=source_agent_name,
            message_mode=message_mode,
            continue_after_reply=continue_after_reply,
            started_at=started_at,
            part_id=part_id if part_id is not None else f"inject_{uuid.uuid4().hex[:12]}",
        )

    @staticmethod
    async def add_system_event_part(
        conversation_id: str,
        content: str,
        part_id: str,
        extra_metadata: dict[str, Any] | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
    ) -> ConversationPartData:
        """Add or update a durable system-authored conversation event.

        If a part with the same ``part_id`` already exists (e.g. artifact
        content was refreshed), the content and extra_metadata are replaced
        in-place while the original seq is preserved.

        ``parent_call_id`` / ``root_call_id`` scope the event under a specific
        execution call (e.g. a sub-agent container) so the timeline can render
        it nested in the right tree. Pass ``None`` for top-level conversation
        events.

        Stored rows use ``part_type='system_event'``. The rendered envelope
        is ``<system_events>``.
        """
        if not isinstance(part_id, str) or not part_id.strip():
            raise ValueError("part_id is required for system event parts")
        db = await get_database()
        metadata = json_object_arg(extra_metadata, "extra_metadata")
        existing = await db.update_conversation_part(
            part_id,
            {
                "content": content,
                "extra_metadata": metadata,
                "completed_at": utc_now_naive(),
            },
            bump_conversation_activity=True,
        )
        if existing:
            return existing
        seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
        try:
            return await db.create_conversation_part(
                ConversationService._system_event_part_data(
                    conversation_id=conversation_id,
                    content=content,
                    part_id=part_id,
                    extra_metadata=metadata,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    seq=seq,
                )
            )
        except IntegrityError as exc:
            replayed = await db.update_conversation_part(
                part_id,
                {
                    "content": content,
                    "extra_metadata": metadata,
                    "completed_at": utc_now_naive(),
                },
                bump_conversation_activity=True,
            )
            if replayed is not None:
                return replayed
            if (
                sqlstate(exc) == PG_UNIQUE_VIOLATION
                and constraint_name(exc) == "idx_cp_conversation_seq"
                and hasattr(db, "repair_conversation_part_seq_counter")
            ):
                await db.repair_conversation_part_seq_counter(conversation_id)
                retry_seq = await ConversationService.reserve_conversation_part_seq_block(
                    conversation_id,
                    block_size=1,
                )
                return await db.create_conversation_part(
                    ConversationService._system_event_part_data(
                        conversation_id=conversation_id,
                        content=content,
                        part_id=part_id,
                        extra_metadata=metadata,
                        parent_call_id=parent_call_id,
                        root_call_id=root_call_id,
                        seq=retry_seq,
                    )
                )
            raise

    @staticmethod
    def _system_event_part_data(
        *,
        conversation_id: str,
        content: str,
        part_id: str,
        extra_metadata: dict[str, Any],
        parent_call_id: str | None,
        root_call_id: str | None,
        seq: int,
    ) -> ConversationPartData:
        return ConversationPartData(
            id=part_id,
            conversation_id=conversation_id,
            part_type=SYSTEM_EVENT_PART_TYPE,
            seq=seq,
            content=content,
            extra_metadata=extra_metadata,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            started_at=utc_now_naive(),
        )

    @staticmethod
    async def get_conversation_parts(
        conversation_id: str,
        parent_call_id: str | None = "__unset__",
        limit: int | None = None,
        offset: int = 0,
        min_seq: int | None = None,
        part_type: str | None = None,
        part_types: Collection[str] | None = None,
        root_call_id: str | None = None,
        extra_metadata_contains: dict[str, Any] | None = None,
        include_replaced: bool = False,
        omit_summarized_tool_output: bool = False,
        *,
        hydrate_trace_payloads: bool = True,
        newest_first: bool = False,
        root_scope_only: bool = False,
        session: Any | None = None,
    ) -> list[ConversationPartData]:
        """Get conversation parts, optionally filtered by parent_call_id.

        ``omit_summarized_tool_output`` leaves ``output_data`` unloaded (``None``)
        on tool_response rows whose cached summary stands in for it, for readers
        such as the timeline that render the summary instead of the full output.

        Canonical replay readers should rely on the unbounded default. Callers that
        want pagination must pass an explicit `limit` and `offset`.
        If min_seq is provided, only parts with seq > min_seq are returned.
        If part_type (exact) or part_types (any-of set) or root_call_id are
        provided, only matching rows are returned.
        If ``include_replaced`` is true, the active-view filter is bypassed —
        cancellation needs to see replaced rows whose underlying execution may
        still be running. LLM replay skips diagnostic payload hydration while
        retaining every row for cache cursor accounting.
        """
        db = await get_database()
        return await db.get_conversation_parts(
            conversation_id,
            parent_call_id=parent_call_id,
            limit=limit,
            offset=offset,
            min_seq=min_seq,
            part_type=part_type,
            part_types=part_types,
            root_call_id=root_call_id,
            extra_metadata_contains=extra_metadata_contains,
            include_replaced=include_replaced,
            omit_summarized_tool_output=omit_summarized_tool_output,
            hydrate_trace_payloads=hydrate_trace_payloads,
            newest_first=newest_first,
            root_scope_only=root_scope_only,
            session=session,
        )

    @staticmethod
    async def count_scope_execution_requests_by_status(conversation_id: str, parent_call_id: str) -> dict[str, int]:
        """Tool and sub-agent calls made directly in one execution scope, counted by status."""
        db = await get_database()
        return await db.count_scope_execution_requests_by_status(conversation_id, parent_call_id)

    @staticmethod
    async def get_first_conversation_part_contents(
        conversation_ids: Collection[str],
        *,
        part_type: str,
        extra_metadata_contains: dict[str, Any],
        content_limit: int,
    ) -> dict[str, str | None]:
        """Return the earliest matching active part content for each conversation."""
        if not conversation_ids:
            return {}
        db = await get_database()
        return await db.get_first_conversation_part_contents(
            conversation_ids,
            part_type=part_type,
            extra_metadata_contains=extra_metadata_contains,
            content_limit=content_limit,
        )

    @staticmethod
    async def get_conversation_parts_around_seqs(
        conversation_id: str,
        anchor_seqs: Collection[int],
        *,
        radius: int,
        parent_call_id: str | None = None,
    ) -> list[ConversationPartData]:
        """Load bounded all-scope or exact-execution windows around current-recall anchors in one query."""
        db = await get_database()
        return await db.get_conversation_parts_around_seqs(
            conversation_id,
            anchor_seqs,
            radius=radius,
            parent_call_id=parent_call_id,
        )

    @staticmethod
    async def get_latest_root_user_part_before_seq(
        conversation_id: str,
        before_seq: int,
    ) -> ConversationPartData | None:
        """Get the latest visible root user part before ``before_seq``."""
        db = await get_database()
        return await db.get_latest_root_user_part_before_seq(conversation_id, before_seq)

    @staticmethod
    async def list_conversation_message_parts(
        conversation_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ConversationPartData], int]:
        """List flat user/assistant message parts using database-level pagination."""
        db = await get_database()
        return await db.list_conversation_message_parts(conversation_id, limit=limit, offset=offset)

    @staticmethod
    async def count_visible_root_message_parts(conversation_id: str) -> int:
        """Count active root user/assistant message parts visible to users."""
        db = await get_database()
        return await db.count_visible_root_message_parts(conversation_id)

    # Turns the rewriter consumes. The fetch pulls all parts for the
    # conversation (ordered seq ASC by the backend) and the slice below
    # takes the most-recent N after filtering out non-user/agent parts.
    # Bounding the DB fetch by `limit` doesn't work — that returns the
    # OLDEST N parts, not the newest.
    REWRITE_HISTORY_TURNS = 6

    @staticmethod
    async def recent_history_for_rewrite(conversation_id: str | None) -> list[dict[str, Any]]:
        """Return the most recent user/agent turns as role/content dicts for
        the conversation-aware KB query rewriter.

        Empty list on no conversation / fetch failure — the rewriter no-ops
        on empty history so callers can treat "no history" uniformly.
        """
        if not conversation_id:
            return []

        # Pull recent user/agent parts with a DB-side DESC + LIMIT. The
        # buffer (4×) covers interleaved tool/system parts the filter
        # drops. For pathological conversations with many consecutive
        # non-user/non-agent parts the buffer can under-fill, but the
        # rewriter handles short history gracefully.
        import sqlalchemy as sa

        from framework.database.connection import get_database
        from framework.database.migration_models import ConversationPart, visible_root_message_part_filter

        limit = ConversationService.REWRITE_HISTORY_TURNS * 4
        try:
            db = await get_database()
            async with db.async_session_factory() as session:
                stmt = (
                    sa.select(ConversationPart.part_type, ConversationPart.content)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        *visible_root_message_part_filter(),
                    )
                    .order_by(ConversationPart.seq.desc())
                    .limit(limit)
                )
                rows = (await session.execute(stmt)).all()
        except Exception as exc:  # noqa: BLE001 — history is optional; degrade silently
            logger.warning(f"Could not load history for query rewrite: {exc}")
            return []

        # rows came back in DESC order; reverse for chronological output.
        messages: list[dict[str, Any]] = []
        for part_type, content in reversed(rows):
            if not content:
                continue
            messages.append({"role": "user" if part_type == "user" else "assistant", "content": content})
        return messages[-ConversationService.REWRITE_HISTORY_TURNS :]

    @staticmethod
    async def get_finished_sub_agent_invocation_call_ids(
        conversation_id: str,
        tool_name: str,
        before_seq: int,
    ) -> list[str]:
        """Get the sorted call_ids of finished prior invocations of a named sub-agent."""
        db = await get_database()
        return await db.get_finished_sub_agent_invocation_call_ids(conversation_id, tool_name, before_seq)

    @staticmethod
    async def get_sub_agent_history(
        conversation_id: str,
        tool_name: str,
        before_seq: int,
        *,
        min_seq: int | None = None,
    ) -> list[ConversationPartData]:
        """Get scoped sub-agent conversation history from finished previous invocations."""
        db = await get_database()
        return await db.get_sub_agent_history_parts(conversation_id, tool_name, before_seq, min_seq=min_seq)

    @staticmethod
    async def get_pending_injections(
        conversation_id: str,
        parent_call_id: str,
        exclude_part_ids: set[str] | None = None,
    ) -> list[ConversationPartData]:
        """Get injected user parts scoped to a sub-agent execution.

        Returns user parts with extra_metadata.injected = true, excluding any
        part IDs already appended as continuations.
        """
        db = await get_database()
        return await db.get_pending_injections(conversation_id, parent_call_id, exclude_part_ids)

    @staticmethod
    async def get_root_deliverable_system_event_parts_after_seq(
        conversation_id: str,
        after_seq: int,
        trigger_types: frozenset[str],
        exclude_part_ids: set[str] | None = None,
    ) -> list[ConversationPartData]:
        """Root-scope user-authored system events of ``trigger_types`` after ``after_seq``.

        Delivers per-action ``artifact_action`` events (records-table row
        actions, plan actions) and non-blocking ``question_answered`` events to
        a running root agent mid-turn, excluding already-appended part IDs.
        """
        db = await get_database()
        return await db.get_root_deliverable_system_event_parts_after_seq(
            conversation_id,
            after_seq,
            trigger_types,
            exclude_part_ids,
        )

    @staticmethod
    async def mark_parent_reply_consumed_inline(part_id: str) -> None:
        """Mark a parent-agent reply part as already consumed by a waiting child.

        A ``send_and_wait`` child reads the parent's reply directly as its tool
        result. The reply part is also an injected user part, so without this
        marker ``get_pending_injections`` would re-deliver it at the child's next
        turn boundary (double delivery). Stamping ``reply_consumed_inline``
        excludes it from that path while leaving ``injected`` intact for timeline
        rendering and history rebuilding.
        """
        db = await get_database()
        part = await db.get_conversation_part(part_id)
        if part is None:
            raise ValueError(f"Cannot mark parent reply consumed: conversation part not found: {part_id}")
        metadata = dict(part.extra_metadata) if isinstance(part.extra_metadata, dict) else {}
        metadata["reply_consumed_inline"] = True
        await db.update_conversation_part(part_id, {"extra_metadata": metadata}, bump_replay_version=False)

    @staticmethod
    async def get_conversation_part(
        part_id: str,
        *,
        conversation_id: str | None = None,
    ) -> ConversationPartData | None:
        """Fetch a single conversation part, optionally scoped to a conversation."""
        db = await get_database()
        return await db.get_conversation_part(part_id, conversation_id=conversation_id)

    @staticmethod
    async def get_latest_conversation_part_by_id_prefix(
        conversation_id: str,
        id_prefix: str,
    ) -> ConversationPartData | None:
        """Newest part in a conversation whose id starts with ``id_prefix``."""
        db = await get_database()
        return await db.get_latest_conversation_part_by_id_prefix(conversation_id, id_prefix)

    @staticmethod
    async def get_tool_response_by_call_id(
        conversation_id: str,
        call_id: str,
    ) -> ConversationPartData | None:
        """Return the ``tool_response`` part for ``call_id`` scoped to the conversation.

        ``conversation_id`` filtering is enforced in the database query so a
        call_id from another conversation is never loaded only to be discarded
        in application code. Returns ``None`` when no matching tool_response
        exists.
        """
        db = await get_database()
        return await db.get_tool_response_by_call_id(conversation_id, call_id)

    @staticmethod
    async def get_execution_request_by_call_id(
        conversation_id: str,
        call_id: str,
    ) -> ConversationPartData | None:
        """Return the execution request part for ``call_id`` scoped to the conversation."""
        db = await get_database()
        return await db.get_execution_request_by_call_id(conversation_id, call_id)

    @staticmethod
    async def get_execution_response_by_call_id(
        conversation_id: str,
        call_id: str,
    ) -> ConversationPartData | None:
        """Return the execution response part for ``call_id`` scoped to the conversation."""
        db = await get_database()
        return await db.get_execution_response_by_call_id(conversation_id, call_id)

    @staticmethod
    async def get_execution_response_including_replaced(
        conversation_id: str, call_id: str
    ) -> ConversationPartData | None:
        """Inspect source provenance without mistaking a replaced response for a pending one."""
        db = await get_database()
        return await db.get_execution_response_by_call_id(conversation_id, call_id, include_replaced=True)

    @staticmethod
    async def get_execution_responses_by_cache_id(conversation_id: str, cache_id: str) -> list[ConversationPartData]:
        db = await get_database()
        return await db.get_execution_responses_by_cache_id(conversation_id, cache_id)

    @staticmethod
    async def mark_parts_replaced_from_seq(
        conversation_id: str,
        from_seq: int,
        *,
        preserve_part_id: str | None = None,
    ) -> int:
        """Cascade-mark active parts at or above ``from_seq`` as replaced.

        Used by the chat regenerate flow to supersede a user message and
        every part that followed it in the same turn (and any subsequent
        turns), except ``preserve_part_id`` (an already admitted new user
        message). Also strips the
        cached LLM ``last_response_id`` from the conversation row in the
        same transaction so a failed regenerate never leaves a stale
        response_id pointing at a now-replaced response.

        Artifacts the replaced turn's agent calls produced are driven to a
        terminal status (mirroring the reflection-reject cleanup) so a
        regenerated turn never leaves live ``complete``/actionable artifact
        rows detached from any active text part. Returns the count of parts
        replaced.
        """
        db = await get_database()
        replaced_parts = await db.mark_conversation_parts_replaced(
            conversation_id,
            from_seq,
            preserve_part_id=preserve_part_id,
            clear_metadata_keys=(
                ConversationService.LAST_RESPONSE_ID_METADATA_KEY,
                ConversationService.SCOPED_MEMORY_CHECKPOINTS_METADATA_KEY,
            ),
        )
        if replaced_parts:
            replaced_part_ids = {part_id for part_id, _call_id in replaced_parts}
            replaced_call_ids = {call_id for _part_id, call_id in replaced_parts if call_id}
            await ConversationService._supersede_replaced_part_artifacts(
                conversation_id, replaced_part_ids, replaced_call_ids
            )
        return len(replaced_parts)

    @staticmethod
    async def mark_conversation_part_replaced(conversation_id: str, part_id: str) -> bool:
        db = await get_database()
        return await db.mark_conversation_part_replaced(conversation_id, part_id)

    @staticmethod
    async def select_compare_variant(
        conversation_id: str, kept_root_call_id: str, *, selector_user_id: str
    ) -> tuple[list[str], int, "SelectedResponseWriter | None"]:
        """Commit exact scope revocation and replacement before delivering cancellation."""
        db = await get_database()
        roots, replaced_parts, writer = await db.select_conversation_compare_variant(
            conversation_id, kept_root_call_id, selector_user_id=selector_user_id
        )
        if replaced_parts:
            await ConversationService._supersede_replaced_part_artifacts(
                conversation_id,
                {part_id for part_id, _call_id in replaced_parts},
                {call_id for _part_id, call_id in replaced_parts if call_id},
            )
        return roots, len(replaced_parts), writer

    @staticmethod
    async def list_compare_variant_root_call_ids(
        *,
        conversation_id: str,
        root_call_id: str,
    ) -> list[str]:
        """Return every root execution in the same compare group, sorted.

        Variants of one turn share a base handle: variant 0 keeps the turn's
        ``root_call_id`` and the rest are suffixed ``__v1``, ``__v2`` (see
        ``_compare_variant_root_call_id``). Given any member, this resolves the
        base and returns the group members that actually exist as active parts,
        so a caller can never discard a sibling that was never generated.
        """
        base_root_call_id = root_call_id.split(COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR, 1)[0]
        db = await get_database()
        return await db.list_conversation_root_call_ids_with_prefix(
            conversation_id=conversation_id,
            base_root_call_id=base_root_call_id,
            variant_separator=COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR,
        )

    @staticmethod
    async def mark_parts_replaced_by_root_call_ids(
        conversation_id: str,
        root_call_ids: Sequence[str],
    ) -> int:
        """Discard whole root executions — the compare-variant select path.

        Selecting one variant supersedes its siblings. Unlike regenerate, the
        discarded parts are interleaved with the kept ones by ``seq``, so this
        keys on ``root_call_id`` instead of cascading from a seq.

        Artifacts the discarded variants produced are driven to a terminal
        status, mirroring the regenerate cleanup, so a rejected variant never
        leaves live ``complete``/actionable artifact rows behind. Returns the
        count of parts replaced.
        """
        if not root_call_ids:
            return 0
        db = await get_database()
        replaced_parts = await db.mark_conversation_parts_replaced_by_root_call_ids(
            conversation_id,
            root_call_ids,
        )
        if replaced_parts:
            replaced_part_ids = {part_id for part_id, _call_id in replaced_parts}
            replaced_call_ids = {call_id for _part_id, call_id in replaced_parts if call_id}
            await ConversationService._supersede_replaced_part_artifacts(
                conversation_id, replaced_part_ids, replaced_call_ids
            )
        return len(replaced_parts)

    @staticmethod
    async def _supersede_replaced_part_artifacts(
        conversation_id: str, replaced_part_ids: set[str], replaced_call_ids: set[str]
    ) -> None:
        """Drive artifacts produced by the replaced turn to a terminal status.

        A regenerate soft-replaces a turn's parts but the artifacts those parts
        produced stay live unless we supersede them, leaving the review gate
        surfacing drafts from a turn the user discarded. Artifacts record their
        origin under ``created_by_part_id`` in one of three schemes:
          * streamed artifacts use ``artifact_creator_part_id(call_id)``;
          * tool/automation artifacts use the raw ``call_id``;
          * internal-tool artifacts (html_canvas, model_council, model_election,
            podcast_episode) use the user-message part id, which IS one of the
            replaced part row ids.
        Match all three against the discarded turn's parts — and nothing else —
        so exactly that turn's artifacts are superseded, never a still-active
        turn's (no artifact is stamped with an assistant text-segment row id).
        """
        # Imported lazily: ``artifact_service`` -> ``context_writer`` ->
        # ``conversation_service`` is a module-level import cycle.
        from framework.services.artifact_service import ArtifactService, artifact_creator_part_id
        from framework.streaming.artifact_middleware import supersede_streamed_artifacts

        creator_ids = (
            replaced_part_ids | {artifact_creator_part_id(call_id) for call_id in replaced_call_ids} | replaced_call_ids
        )
        artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
        orphaned_ids = [a.id for a in artifacts if a.created_by_part_id in creator_ids]
        if orphaned_ids:
            await supersede_streamed_artifacts(orphaned_ids)

    @staticmethod
    async def invalidate_memory_checkpoint(conversation_id: str) -> None:
        """Clear the LLM memory checkpoint so the next compaction rebuilds it.

        Called when a regenerate touches a part inside the checkpoint's
        covered range — the summary references content that is now
        replaced and would otherwise leak superseded context into future
        turns.
        """
        await ConversationService.update_conversation(
            conversation_id,
            metadata={ConversationService.MEMORY_CHECKPOINT_METADATA_KEY: None},
            return_updated=False,
        )

    @staticmethod
    async def get_conversation_stats(conversation_id: str) -> dict[str, Any]:
        """Get statistics for a conversation."""
        db = await get_database()
        conversation = await db.get_conversation(conversation_id)
        if not conversation:
            return {}

        parts_stats, metrics = await asyncio.gather(
            db.get_conversation_parts_stats(conversation_id),
            db.get_metrics_summary(conversation_id),
        )
        latest_time = parts_stats["latest_time"]

        return {
            "conversation_id": conversation_id,
            "title": conversation.title,
            "created_at": conversation.created_at.isoformat(),
            "updated_at": conversation.updated_at.isoformat(),
            "message_count": parts_stats["total"],
            "role_counts": parts_stats["type_counts"],
            "latest_message_time": latest_time.isoformat() if latest_time else None,
            "metrics": metrics,
            "is_active": conversation.is_active,
        }

    @staticmethod
    async def get_memory_checkpoint(conversation_id: str) -> dict[str, Any] | None:
        """Get the persisted LLM memory checkpoint for a conversation."""
        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            return None
        checkpoint = conversation.metadata.get(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
        return checkpoint if isinstance(checkpoint, dict) else None

    @staticmethod
    async def get_scoped_memory_checkpoint(conversation_id: str, scope_key: str) -> dict[str, Any] | None:
        """Get the LLM memory checkpoint for a scoped agent conversation history."""
        ConversationService._validate_scope_key(scope_key)
        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            return None
        checkpoint = ConversationService._get_scoped_metadata_value(
            conversation.metadata,
            ConversationService.SCOPED_MEMORY_CHECKPOINTS_METADATA_KEY,
            scope_key,
        )
        return checkpoint if isinstance(checkpoint, dict) else None

    @staticmethod
    async def set_memory_checkpoint(conversation_id: str, checkpoint: dict[str, Any]) -> None:
        """Persist the LLM memory checkpoint for a conversation."""
        await ConversationService.update_conversation(
            conversation_id,
            metadata={
                ConversationService.MEMORY_CHECKPOINT_METADATA_KEY: checkpoint,
            },
            return_updated=False,
        )

    @staticmethod
    async def compare_and_set_memory_checkpoint(
        conversation_id: str,
        checkpoint: dict[str, Any],
        expected_updated_at: str | None,
    ) -> bool:
        """
        Optimistic compare-and-set for memory checkpoint persistence.

        Returns True if checkpoint was written, False if compare condition failed.
        """
        db = await get_database()
        return await db.compare_and_set_memory_checkpoint(
            conversation_id=conversation_id,
            checkpoint=checkpoint,
            expected_updated_at=expected_updated_at,
        )

    @staticmethod
    async def compare_and_set_root_memory_checkpoint_source(
        *,
        conversation_id: str,
        checkpoint: dict[str, Any],
        expected_checkpoint: dict[str, Any] | None,
        issuer: dict[str, Any],
        scope_partition_key: str | None,
        covered_prefix: list[dict[str, Any]],
        summary_material: dict[str, Any],
        compacted_count: int,
        parent_call_id: str | None,
        root_call_id: str | None,
        trigger_reason: str | None,
    ) -> str:
        """Atomically persist a root checkpoint proven against its captured source."""
        db = await get_database()
        return await db.compare_and_set_root_memory_checkpoint_source(
            conversation_id=conversation_id,
            checkpoint=checkpoint,
            expected_checkpoint=expected_checkpoint,
            issuer=issuer,
            scope_partition_key=scope_partition_key,
            covered_prefix=covered_prefix,
            summary_material=summary_material,
            compacted_count=compacted_count,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            trigger_reason=trigger_reason,
        )

    @staticmethod
    async def compare_and_set_scoped_memory_checkpoint(
        conversation_id: str,
        scope_key: str,
        checkpoint: dict[str, Any],
        expected_updated_at: str | None,
    ) -> bool:
        """
        Optimistic compare-and-set for scoped memory checkpoint persistence.

        Returns True if checkpoint was written, False if compare condition failed.
        """
        ConversationService._validate_scope_key(scope_key)
        db = await get_database()
        return await db.compare_and_set_scoped_memory_checkpoint(
            conversation_id=conversation_id,
            scope_key=scope_key,
            checkpoint=checkpoint,
            expected_updated_at=expected_updated_at,
        )

    @staticmethod
    async def get_last_response_id(
        conversation_id: str,
        provider: str,
        model: str,
    ) -> str | None:
        """Get a response_id only when the persisted provider and model match exactly."""
        requested_provider = ConversationService._validate_last_response_provider(provider)
        requested_model = validate_last_response_model(model)
        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            return None
        state = ConversationService._deserialize_last_response_state(
            conversation.metadata.get(ConversationService.LAST_RESPONSE_ID_METADATA_KEY)
        )
        if state is None:
            return None
        stored_provider, response_id, stored_model = state
        if stored_provider != requested_provider or stored_model != requested_model:
            return None
        return response_id

    @staticmethod
    async def set_last_response_id(
        conversation_id: str,
        response_id: str,
        provider: str,
        model: str,
    ) -> None:
        """Persist the latest Responses API response_id for a conversation."""
        response_id = ConversationService._validate_last_response_id(response_id)
        provider = ConversationService._validate_last_response_provider(provider)
        model = validate_last_response_model(model)
        await ConversationService.update_conversation(
            conversation_id,
            metadata={
                ConversationService.LAST_RESPONSE_ID_METADATA_KEY: {
                    "provider": provider,
                    "response_id": response_id,
                    "model": model,
                }
            },
            return_updated=False,
        )

    @staticmethod
    async def clear_last_response_id(conversation_id: str) -> None:
        """Clear the persisted Responses API response_id for a conversation."""
        await ConversationService.update_conversation(
            conversation_id,
            metadata={ConversationService.LAST_RESPONSE_ID_METADATA_KEY: None},
            return_updated=False,
        )
