# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import datetime
from inspect import isawaitable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, String, and_, any_, bindparam, case, func, or_, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import set_committed_value

from framework.database._postgresql_helpers import _attachment_link_conflicts, _escape_like_pattern
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
    TRACE_PHASE_PART_TYPES,
    AttachmentLinkingError,
    ConversationPartData,
    ConversationTruncationBlocked,
    compare_variant_group,
    is_user_visible_part,
)
from framework.database.migration_models import (
    ArtifactInstance,
    Attachment,
    ConversationPart,
    ConversationRun,
    active_parts_filter,
    visible_message_flag_predicates,
    visible_root_message_part_filter,
)
from framework.exceptions import OptimisticLockError
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import CACHED_TOOL_RESULT_KEY
from framework.observability.trace_payloads import (
    TracePhasePayloadWrite,
    decode_trace_phase_payload,
    encode_trace_phase_payload,
)
from framework.services.agent_chat_error_classifier import ERROR_CLASSIFICATION_KEYS
from framework.services.child_notice_receipts import REGISTER_RECEIPT_SQL, is_root_receipt
from framework.services.conversation_stream_signatures import pending_execution_signature
from framework.services.execution_contract import (
    EXECUTION_REQUEST_PART_TYPES,
    EXECUTION_RESPONSE_PART_TYPES,
    PENDING_EXECUTION_STATUSES,
    is_execution_request_part_type,
    is_terminal_status,
    response_part_type_for_request,
)
from framework.streaming.conversation_stream_notifications import (
    notify_conversation_stream_changed,
    notify_conversation_streams_changed,
)
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.db_session import session_scope
from framework.workflow_output import WORKFLOW_OUTPUT_METADATA_KEY

if TYPE_CHECKING:
    from framework.services.response_write_fences import SelectedResponseWriter

logger = get_logger()


async def _fence_root_turn(session: AsyncSession, conversation_id: str) -> None:
    # Deferred because connection.py imports this database implementation.
    from framework.services.conversation_root_turn_service import fence_current_root_turn

    await fence_current_root_turn(session, conversation_id)


# Committed root-wake intents not yet run: they keep a conversation stream live
# between a child's completion or message and its parent's turn.
PENDING_ROOT_WAKE_SQL = """
    EXISTS (
        SELECT 1 FROM persistence_outbox
        WHERE handler IN ('trigger_background_follow_up', 'trigger_child_message_wake')
          AND payload->>'conversation_id' = :conversation_id
          AND next_retry_at < 'infinity'::timestamptz
    ) OR EXISTS (
        SELECT 1 FROM batch_jobs
        WHERE metadata->>'operation' IN ('background_completion_follow_up', 'child_message_wake')
          AND status IN ('queued', 'processing')
          AND metadata->'config'->>'conversation_id' = :conversation_id
    ) OR EXISTS (
        SELECT 1 FROM batch_jobs
        WHERE metadata->>'operation' = 'agent_message_wake'
          AND status IN ('queued', 'processing')
          AND metadata->'config'->>'conversation_id' = :conversation_id
    )
"""


class _ConversationPartsMixin:
    if TYPE_CHECKING:
        _FIELD_TO_COLUMN: dict[str, str]

        def _conversation_part_update_value(self, key: str, value: Any) -> Any: ...

    # Operational metadata: row bookkeeping the LLM never sees when history is
    # replayed. Everything NOT listed here is assumed replay-visible, so a key
    # this module has never heard of costs a snapshot rebuild rather than
    # serving history the model has already outgrown. An allowlist of
    # replay-visible keys had the failure the other way round: whoever adds the
    # next replayed sidecar has no reason to visit this file, and their key
    # would silently be classified invisible.
    #
    # Only the two update paths that pass ``bump_structural_version=False``
    # (``checkpoint_assistant_message_state`` and ``complete_execution_part``)
    # consult this, so the list covers exactly the keys those writes carry.
    _NON_REPLAY_METADATA_KEYS = frozenset(
        {
            # Durable streaming checkpoint state (ExecutionService).
            "content_type",
            "stream_state",
            "partial",
            "trace_transcript",
            "trace_phase_name",
            # Failure classification for the error UI.
            "is_error",
            "error_type",
            "error_message",
            "error_info",
            *ERROR_CLASSIFICATION_KEYS,
            # Final-turn markers read by the timeline and workflow output, not
            # by the history rebuilder.
            "final_response",
            WORKFLOW_OUTPUT_METADATA_KEY,
            "truncated",
            # Execution timing and outcome bookkeeping.
            "queued_at",
            "queued_ms",
            "approval_requested_at",
            "approval_wait_ms",
            "tool_timing_ms",
            "completed_at_source",
            "terminal_outcome",
            "cancelled",
            # The models and reasoning effort a tool call's own LLM requests ran with.
            "models_used",
            "primary_reasoning_effort",
            # The model and reasoning effort a sub-agent call was asked to use, shown beside what ran.
            "requested_model",
            "requested_reasoning_effort",
        }
    )
    _CANONICAL_REPLAY_COLUMNS = frozenset(
        {
            "part_type",
            "seq",
            "content",
            "enrichment_data",
            "call_id",
            "parent_call_id",
            "root_call_id",
            "tool_name",
            "input_data",
            "output_data",
            "error_info",
            "extra_metadata",
            "started_at",
            "replaced_at",
        }
    )

    def _apply_part_updates(self, row: ConversationPart, updates: dict[str, Any]) -> bool:
        """Apply validated updates and report whether replay-visible state changed."""
        canonical_replay_change = False
        for key, value in updates.items():
            column = self._FIELD_TO_COLUMN.get(key, key)
            if not hasattr(row, column):
                raise ValueError(f"Unknown conversation part update field {key!r}")
            update_value = self._conversation_part_update_value(column, value)
            current_value = getattr(row, column)
            if column == "extra_metadata":
                current_value = self._replay_metadata(current_value)
                replay_value = self._replay_metadata(update_value)
            else:
                replay_value = update_value
            if column in self._CANONICAL_REPLAY_COLUMNS and current_value != replay_value:
                canonical_replay_change = True
            setattr(row, column, update_value)
        return canonical_replay_change

    @classmethod
    def _replay_metadata(cls, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            return {}
        return {key: item for key, item in value.items() if key not in cls._NON_REPLAY_METADATA_KEYS}

    @staticmethod
    def _part_is_structural_history_write(part: ConversationPartData) -> bool:
        metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
        return metadata.get("trigger_type") == "history_compaction"

    def _conversation_part_model_from_data(self, part: ConversationPartData) -> ConversationPart:
        return ConversationPart(
            id=part.id,
            conversation_id=part.conversation_id,
            part_type=part.part_type,
            seq=part.seq,
            content=part.content,
            enrichment_data=part.enrichment_data,
            call_id=part.call_id,
            parent_call_id=part.parent_call_id,
            root_call_id=part.root_call_id,
            tool_name=part.tool_name,
            input_data=part.input_data,
            output_data=part.output_data,
            error_info=part.error_info,
            status=part.status,
            started_at=part.started_at or utc_now_naive(),
            completed_at=part.completed_at,
            duration_ms=part.duration_ms,
            display_metadata=part.display_metadata,
            extra_metadata=part.extra_metadata,
            feedback=part.feedback,
            feedback_updated_at=part.feedback_updated_at,
        )

    async def _bump_conversation_activity_for_part(self, session: AsyncSession, part: ConversationPartData) -> None:
        is_visible = is_user_visible_part(
            part.part_type,
            parent_call_id=part.parent_call_id,
            extra_metadata=part.extra_metadata,
        )
        structural_clause = (
            ", structural_version = structural_version + 1" if self._part_is_structural_history_write(part) else ""
        )
        params: dict[str, Any] = {}
        if is_root_receipt(
            part_type=part.part_type, parent_call_id=part.parent_call_id, extra_metadata=part.extra_metadata
        ):
            if type(part.seq) is not int:
                raise ValueError("A child-notice receipt requires its seq")
            structural_clause += f", {REGISTER_RECEIPT_SQL}"
            params["receipt_seq"] = part.seq
        # ``GREATEST`` clamps both timestamps monotonically — two concurrent
        # inserts that capture ``now`` in Python may commit in the opposite
        # order, and a naked SET would let the later commit drag
        # ``last_message_at`` / ``updated_at`` backwards. ``COALESCE`` covers
        # the row-with-NULL case (no prior bump) so the first writer wins.
        await session.execute(
            text(
                "UPDATE conversations "  # noqa: S608  # QRY-5: structural_clause is '' or the literal structural_version bump; values are binds
                "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
                "    last_message_at = CASE "
                "        WHEN :is_visible "
                "        THEN GREATEST(COALESCE(last_message_at, 'epoch'::timestamp), :now) "
                "        ELSE last_message_at "
                "    END, "
                "    replay_version = replay_version + 1, "
                "    append_seq = append_seq + 1"
                f"{structural_clause} "
                "WHERE id = :conversation_id"
            ),
            {
                "now": utc_now_naive(),
                "is_visible": is_visible,
                "conversation_id": part.conversation_id,
                **params,
            },
        )

    async def _bump_conversation_activity_for_artifact(self, session: AsyncSession, conversation_id: str) -> None:
        """Update required stream/replay cursors in the artifact writer's transaction."""
        await self._execute_artifact_conversation_activity_bump(session, conversation_id)

    async def _upsert_trace_phase_payloads_in_session(
        self,
        session: AsyncSession,
        payloads: Sequence[TracePhasePayloadWrite],
    ) -> list[str]:
        """Upsert payload links/blobs inside a transaction savepoint."""
        # Keep a trace event's sidecar rows all-or-nothing while preserving the
        # caller's surrounding transaction.
        changed = []
        async with session.begin_nested():
            for payload in payloads:
                if await self._upsert_trace_phase_payload_in_session(session, payload):
                    changed.append(payload.part_id)
        return changed

    async def _upsert_trace_phase_payload_in_session(
        self,
        session: AsyncSession,
        payload: TracePhasePayloadWrite,
    ) -> bool:
        if not isinstance(payload.part_id, str) or not payload.part_id:
            raise ValueError("trace phase payload part_id must be a non-empty string")
        if not isinstance(payload.payload, dict):
            raise ValueError("trace phase payload must be a JSON object")

        try:
            encoded = encode_trace_phase_payload(payload.payload)
        except (OSError, TypeError, ValueError) as exc:
            logger.error(
                f"Failed to encode trace phase payload for part {payload.part_id}: {exc}",
                event="trace_phase_payload.encode_failed",
                data={"part_id": payload.part_id, "error": str(exc)},
            )
            raise ValueError("trace phase payload must be JSON-serializable") from exc

        insert_result = await session.execute(
            text(
                "INSERT INTO agent_lab_trace_phase_blobs (hash, content, byte_size) "
                "VALUES (:hash, :content, :byte_size) "
                "ON CONFLICT (hash) DO NOTHING "
                "RETURNING hash"
            ),
            {
                "hash": encoded.content_hash,
                "content": encoded.compressed_content,
                "byte_size": encoded.byte_size,
            },
        )
        if insert_result.scalar_one_or_none() is None:
            existing_result = await session.execute(
                text("SELECT content, byte_size FROM agent_lab_trace_phase_blobs WHERE hash = :hash"),
                {"hash": encoded.content_hash},
            )
            existing = existing_result.mappings().one()
            if (
                bytes(existing["content"]) != encoded.compressed_content
                or int(existing["byte_size"]) != encoded.byte_size
            ):
                raise ValueError("trace phase payload hash collision detected")

        params: dict[str, Any] = {
            "part_id": payload.part_id,
            "content_hash": encoded.content_hash,
            "created_at": payload.created_at,
        }
        if payload.created_at is not None:
            link_result = await session.execute(
                text(
                    "INSERT INTO agent_lab_trace_phase_payloads (part_id, content_hash, created_at) "
                    "VALUES (:part_id, :content_hash, :created_at) "
                    "ON CONFLICT (part_id) DO UPDATE SET "
                    "content_hash = EXCLUDED.content_hash, created_at = EXCLUDED.created_at "
                    "WHERE ROW(agent_lab_trace_phase_payloads.content_hash, agent_lab_trace_phase_payloads.created_at) "
                    "IS DISTINCT FROM ROW(EXCLUDED.content_hash, EXCLUDED.created_at) RETURNING part_id"
                ),
                params,
            )
        else:
            link_result = await session.execute(
                text(
                    "INSERT INTO agent_lab_trace_phase_payloads (part_id, content_hash) "
                    "VALUES (:part_id, :content_hash) "
                    "ON CONFLICT (part_id) DO UPDATE SET content_hash = EXCLUDED.content_hash "
                    "WHERE agent_lab_trace_phase_payloads.content_hash IS DISTINCT FROM EXCLUDED.content_hash "
                    "RETURNING part_id"
                ),
                params,
            )

        return link_result.scalar_one_or_none() is not None

    async def upsert_trace_phase_payloads(
        self,
        payloads: Sequence[TracePhasePayloadWrite],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Persist compressed trace-phase payloads.

        When ``session`` is supplied, the caller owns the transaction and must
        commit or roll back the surrounding unit of work. Without a supplied
        session this method opens its own session and commits before returning.
        """
        if not payloads:
            return

        if session is not None:
            await self._upsert_trace_phase_payloads_in_session(session, payloads)
            return

        try:
            async with self.async_session_factory() as own_session:
                changed = await self._upsert_trace_phase_payloads_in_session(own_session, payloads)
                conversations = (
                    list(
                        (
                            await own_session.scalars(
                                select(ConversationPart.conversation_id)
                                .where(ConversationPart.id.in_(changed))
                                .distinct()
                            )
                        ).all()
                    )
                    if changed
                    else []
                )
                await own_session.commit()
            if conversations:
                await notify_conversation_streams_changed(conversations)
        except SQLAlchemyError as exc:
            logger.error(f"Failed to persist compressed trace phase payloads: {exc}")
            raise

    async def _get_trace_phase_payload_rows(
        self,
        session: AsyncSession,
        parts: Sequence[ConversationPart | ConversationPartData],
    ) -> Sequence[RowMapping]:
        phase_part_ids = [part.id for part in parts if part.part_type in TRACE_PHASE_PART_TYPES]
        if not phase_part_ids:
            return []

        result = await session.execute(
            text(
                "SELECT p.part_id, p.content_hash, b.content "
                "FROM agent_lab_trace_phase_payloads p "
                "JOIN agent_lab_trace_phase_blobs b ON b.hash = p.content_hash "
                "WHERE p.part_id IN :part_ids"
            ).bindparams(bindparam("part_ids", expanding=True)),
            {"part_ids": phase_part_ids},
        )

        return result.mappings().all()

    async def _hydrate_trace_phase_payloads(
        self,
        session: AsyncSession,
        parts: list[ConversationPartData],
    ) -> list[ConversationPartData]:
        rows = await self._get_trace_phase_payload_rows(session, parts)
        return self._decode_trace_phase_payload_rows(parts, rows)

    @staticmethod
    def _decode_trace_phase_payload_rows(
        parts: list[ConversationPartData],
        rows: Sequence[RowMapping],
    ) -> list[ConversationPartData]:
        payloads_by_part_id: dict[str, dict[str, Any]] = {}
        for row in rows:
            part_id = str(row["part_id"])
            try:
                payloads_by_part_id[part_id] = decode_trace_phase_payload(
                    bytes(row["content"]),
                    bytes(row["content_hash"]),
                )
            except (OSError, ValueError, TypeError) as exc:
                logger.warning(
                    f"Failed to hydrate compressed trace phase payload for part_id={part_id}: {exc}",
                    event="trace_phase_payload.hydrate_failed",
                    data={"part_id": part_id, "error": str(exc)},
                )

        if not payloads_by_part_id:
            return parts

        hydrated_parts: list[ConversationPartData] = []
        for part in parts:
            payload = payloads_by_part_id.get(part.id)
            if payload is None:
                hydrated_parts.append(part)
                continue

            updates: dict[str, Any] = {}
            for field_name in ("input_data", "output_data", "error_info"):
                if field_name not in payload:
                    continue
                value = payload[field_name]
                if value is not None and not isinstance(value, dict):
                    logger.warning(
                        f"Compressed trace phase payload field {field_name} is not an object for part_id={part.id}",
                        event="trace_phase_payload.field_invalid",
                        data={"part_id": part.id, "field": field_name, "value_type": type(value).__name__},
                    )
                    continue
                updates[field_name] = value

            hydrated_parts.append(part.model_copy(update=updates) if updates else part)
        return hydrated_parts

    @staticmethod
    async def _execute_artifact_conversation_activity_bump(session: Any, conversation_id: str) -> None:
        await session.execute(
            text(
                "UPDATE conversations "
                "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
                "    replay_version = replay_version + 1 "
                "WHERE id = :conversation_id"
            ),
            {"now": utc_now_naive(), "conversation_id": conversation_id},
        )

    async def _reserve_conversation_part_seq_block_in_session(
        self,
        session: AsyncSession,
        *,
        conversation_id: str,
        block_size: int,
    ) -> int:
        """Reserve seqs after clamping the counter to persisted parts."""
        self._validate_conversation_part_seq_block_size(block_size)
        await _fence_root_turn(session, conversation_id)

        result = await session.execute(
            text(
                """
                UPDATE conversations
                SET next_conversation_part_seq = GREATEST(
                    next_conversation_part_seq,
                    (
                        SELECT COALESCE(MAX(seq), -1) + 1
                        FROM conversation_parts
                        WHERE conversation_id = :conversation_id
                    )
                ) + :block_size
                WHERE id = :conversation_id
                RETURNING next_conversation_part_seq - :block_size AS start_seq
                """
            ),
            {"conversation_id": conversation_id, "block_size": block_size},
        )
        row = result.first()
        if row is None:
            raise ValueError(f"Conversation not found: {conversation_id}")
        return int(row.start_seq)

    @staticmethod
    def _validate_conversation_part_seq_block_size(block_size: int) -> None:
        if type(block_size) is not int:
            raise ValueError("block_size must be an integer")
        if block_size <= 0:
            raise ValueError("block_size must be > 0")

    async def _upsert_system_events_or_bump_conversation_activity(
        self,
        session: AsyncSession,
        *,
        conversation_id: str,
        system_events: Sequence[dict[str, Any]],
    ) -> None:
        if system_events:
            await self._upsert_system_event_parts(
                session,
                conversation_id=conversation_id,
                system_events=system_events,
            )
        else:
            await self._bump_conversation_activity_for_artifact(session, conversation_id)

    @staticmethod
    async def _build_system_events(
        builder: Callable[..., Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]]] | None,
        *args: Any,
    ) -> Sequence[dict[str, Any]]:
        if builder is None:
            return ()
        result = builder(*args)
        if isawaitable(result):
            return await result
        return result

    @staticmethod
    def _raise_if_artifact_version_mismatch(
        db_artifact: ArtifactInstance,
        artifact_id: str,
        expected_version: int | None,
    ) -> None:
        if expected_version is None:
            return
        stored = db_artifact.content
        stored_ver = stored.get("version") if isinstance(stored, dict) else None
        if stored_ver != expected_version:
            raise OptimisticLockError(
                f"Optimistic lock failed: artifact {artifact_id} version is "
                f"{stored_ver!r}, expected {expected_version} (concurrent update?)"
            )

    async def _create_conversation_part_in_session(
        self,
        session: AsyncSession,
        part: ConversationPartData,
        *,
        commit: bool,
    ) -> ConversationPartData:
        from framework.services.response_write_fences import fence_part_writer_in_session

        await fence_part_writer_in_session(session, part)
        return await self._insert_conversation_part_in_session(session, part, commit=commit)

    async def _insert_conversation_part_in_session(
        self, session: AsyncSession, part: ConversationPartData, *, commit: bool
    ) -> ConversationPartData:
        """Insert a part after its owning generated-write or typed-input guard."""
        db_part = self._conversation_part_model_from_data(part)
        session.add(db_part)
        await self._bump_conversation_activity_for_part(session, part)
        if commit:
            await session.commit()
        else:
            await session.flush()
        return self._conversation_part_to_data(db_part)

    async def create_conversation_part(
        self,
        part: ConversationPartData,
        *,
        session: AsyncSession | None = None,
    ) -> ConversationPartData:
        """Create a new conversation part record.

        Also bumps the parent conversation's ``updated_at`` so the sidebar's
        most-recently-active sort sees new-message activity (a pure INSERT on
        ``conversation_parts`` would leave the parent's ``onupdate=now()``
        untouched). ``last_message_at`` is bumped only when the part is
        user-visible (see ``is_user_visible_part``) so the SPA's unread-dot
        comparison ignores tool/system/sub-agent churn.

        When this owns the session, the stream wake fires after the session
        context exits: the notification still follows the commit, but it no
        longer holds one of the few pooled DB connections across Redis I/O —
        which a streamed response does roughly 25 times per response. A
        caller-supplied session owns its own commit, and with it its own
        notification.
        """
        try:
            if session is not None:
                return await self._create_conversation_part_in_session(session, part, commit=False)
            async with self.async_session_factory() as owned_session:
                created = await self._create_conversation_part_in_session(owned_session, part, commit=True)
            await notify_conversation_stream_changed(part.conversation_id)
            return created
        except IntegrityError as e:
            # PK collisions (outbox idempotent retry) and FK violations
            # (missing conversation) are both absorbed by the upstream
            # outbox handler so the row DELETEs cleanly. DEBUG, not ERROR
            # — a per-row stack trace flooded logs whenever a crashed
            # stream left behind dead outbox rows.
            logger.debug(f"Integrity error creating conversation part {part.id}: {e}")
            raise
        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation part {part.id}: {e}")
            raise

    async def create_conversation_part_with_attachments(
        self,
        part: ConversationPartData,
        attachment_ids: Sequence[str],
    ) -> ConversationPartData:
        """Create a conversation part and link uploaded attachments atomically."""
        try:
            async with self.async_session_factory() as session:
                await _fence_root_turn(session, part.conversation_id)
                result = await session.execute(
                    select(Attachment).where(Attachment.id.in_(attachment_ids)).with_for_update()
                )
                attachments_by_id = {attachment.id: attachment for attachment in result.scalars().all()}
                unlinked_ids: list[str] = []
                already_linked_ids: list[str] = []
                for attachment_id in attachment_ids:
                    attachment = attachments_by_id.get(attachment_id)
                    if attachment is None:
                        unlinked_ids.append(attachment_id)
                    elif _attachment_link_conflicts(
                        attachment,
                        part_id=part.id,
                        conversation_id=part.conversation_id,
                    ):
                        unlinked_ids.append(attachment_id)
                        already_linked_ids.append(attachment_id)

                if unlinked_ids:
                    raise AttachmentLinkingError(
                        unlinked_ids,
                        already_linked_ids=already_linked_ids,
                    )

                db_part = self._conversation_part_model_from_data(part)
                session.add(db_part)
                await self._bump_conversation_activity_for_part(session, part)
                # The attachment FK targets this row; flush before mutating attachments
                # so SQLAlchemy cannot emit attachment UPDATEs before the part INSERT.
                await session.flush()

                for attachment_id in attachment_ids:
                    attachment = attachments_by_id[attachment_id]
                    attachment.part_id = part.id
                    if attachment.conversation_id is None:
                        attachment.conversation_id = part.conversation_id

                await session.commit()
                created = self._conversation_part_to_data(db_part)
            # Post-commit, and outside the session, so the pooled connection is
            # already back in the pool before the Redis wake goes out.
            await notify_conversation_stream_changed(part.conversation_id)
            return created
        except IntegrityError as e:
            logger.debug(f"Integrity error creating conversation part {part.id} with attachments: {e}")
            raise
        except AttachmentLinkingError:
            raise
        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation part {part.id} with attachments: {e}")
            raise

    async def update_conversation_part(
        self,
        part_id: str,
        updates: dict[str, Any],
        *,
        bump_conversation_activity: bool = False,
        bump_replay_version: bool = True,
        bump_structural_version: bool = True,
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Update an existing conversation part record.

        ``bump_conversation_activity`` refreshes the parent conversation's
        activity/replay metadata. For visible root messages this also bumps
        ``last_message_at`` for unread calculations.

        ``bump_structural_version`` controls whether replay-version activity
        invalidates the structural history snapshot. A caller may suppress
        that invalidation for bookkeeping-only updates; a changed canonical
        replay field still invalidates the snapshot.
        """

        async def _update(active_session: AsyncSession, *, commit: bool) -> ConversationPartData | None:
            db_part = await active_session.get(ConversationPart, part_id)
            if not db_part:
                logger.debug(f"Conversation part {part_id} not found")
                return None
            from framework.services.response_write_fences import fence_part_writer_in_session

            # User feedback annotates saved output; its caller owns editor authorization.
            if not updates or not updates.keys() <= {"feedback", "feedback_updated_at"}:
                await fence_part_writer_in_session(active_session, db_part)
            await active_session.execute(
                text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                {"conversation_id": db_part.conversation_id},
            )

            canonical_replay_change = self._apply_part_updates(db_part, updates)

            if updates.get("status") in ["completed", "failed", "cancelled"] and db_part.completed_at is None:
                db_part.completed_at = utc_now_naive()
            structural_bump = bump_structural_version or canonical_replay_change
            if bump_conversation_activity:
                # Visibility is computed against the POST-setattr ORM
                # state, so this answers "does the part look visible
                # AFTER this write?" — the semantics are: a write that
                # makes a part newly visible bumps ``last_message_at``;
                # a write that retroactively hides an already-bumped
                # part (e.g. moderation flips ``ui_hidden=True``) does
                # NOT roll the column back. ``last_message_at`` answers
                # "was there ever visible activity?", not "is the
                # latest activity visible right now?" — a roll-back
                # would also race with concurrent visible writes.
                is_visible = is_user_visible_part(
                    db_part.part_type,
                    parent_call_id=db_part.parent_call_id,
                    extra_metadata=db_part.extra_metadata,
                )
                # GREATEST + COALESCE-to-epoch keeps both timestamps
                # monotonic under concurrent commits — see the same
                # pattern in ``create_conversation_part``.
                replay_clause = ""
                if bump_replay_version:
                    replay_clause = ", replay_version = replay_version + 1"
                    if structural_bump:
                        replay_clause += ", structural_version = structural_version + 1"
                elif structural_bump:
                    replay_clause = ", structural_version = structural_version + 1"
                await active_session.execute(
                    text(
                        "UPDATE conversations "  # noqa: S608  # QRY-5: replay_clause is built from literal replay/structural_version bumps; values are binds
                        "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
                        "    last_message_at = CASE "
                        "        WHEN :is_visible "
                        "        THEN GREATEST(COALESCE(last_message_at, 'epoch'::timestamp), :now) "
                        "        ELSE last_message_at "
                        f"    END{replay_clause} "
                        "WHERE id = :conversation_id"
                    ),
                    {
                        "now": utc_now_naive(),
                        "is_visible": is_visible,
                        "conversation_id": db_part.conversation_id,
                    },
                )
            elif bump_replay_version:
                structural_clause = ", structural_version = structural_version + 1" if structural_bump else ""
                await active_session.execute(
                    text(
                        "UPDATE conversations "  # noqa: S608  # QRY-5: structural_clause is '' or the literal structural_version bump
                        "SET replay_version = replay_version + 1 "
                        f"{structural_clause} "
                        "WHERE id = :conversation_id"
                    ),
                    {"conversation_id": db_part.conversation_id},
                )
            elif structural_bump:
                await active_session.execute(
                    text(
                        "UPDATE conversations "
                        "SET structural_version = structural_version + 1 "
                        "WHERE id = :conversation_id"
                    ),
                    {"conversation_id": db_part.conversation_id},
                )

            if commit:
                await active_session.commit()
            else:
                await active_session.flush()
            return self._conversation_part_to_data(db_part)

        try:
            if session is not None:
                return await _update(session, commit=False)
            async with self.async_session_factory() as owned_session:
                updated = await _update(owned_session, commit=True)
            # Post-commit, and outside the session, so the pooled connection is
            # already back in the pool before the Redis wake goes out.
            if updated is not None:
                await notify_conversation_stream_changed(updated.conversation_id)
            return updated
        except SQLAlchemyError as e:
            logger.error(f"Failed to update conversation part {part_id}: {e}")
            raise

    async def complete_execution_part_atomic(
        self,
        *,
        request_part_id: str,
        response_part_id: str,
        request_updates: dict[str, Any],
        response_updates: dict[str, Any],
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Apply request UPDATE + response UPSERT in a single transaction.

        Wrapping the request UPDATE and the response INSERT/UPDATE in one
        session makes completion all-or-nothing: a connection drop between
        the two operations can't leave the request marked ``completed``
        with no matching response.

        When this owns the session, the stream wake fires after the session
        context exits — same ordering contract as ``create_conversation_part``
        and ``update_conversation_part``. A caller-supplied session owns its
        own commit, and with it its own notification.
        """

        async def _complete(active_session: AsyncSession, *, commit: bool) -> ConversationPartData | None:
            conversation_id_result = await active_session.execute(
                select(ConversationPart).where(ConversationPart.id == request_part_id)
            )
            request_hint = conversation_id_result.scalar_one_or_none()
            if request_hint is None:
                return None
            request_conversation_id = request_hint.conversation_id
            from framework.services.response_write_fences import fence_execution_completion_in_session

            await fence_execution_completion_in_session(
                active_session, request_hint, response_part_id, request_updates, response_updates
            )
            await active_session.execute(
                text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                {"conversation_id": request_conversation_id},
            )
            request_row = await active_session.get(ConversationPart, request_part_id, with_for_update=True)
            if request_row is None:
                return None
            if not is_execution_request_part_type(request_row.part_type):
                raise ValueError(
                    f"Execution completion requires a request row, got part_type={request_row.part_type!r}"
                )
            if is_terminal_status(request_row.status):
                response_row = await active_session.get(ConversationPart, response_part_id)
                return self._conversation_part_to_data(response_row) if response_row is not None else None

            request_values = dict(request_updates)
            response_values = dict(response_updates)

            completed_at = response_values.get("completed_at") or request_values.get("completed_at")
            if completed_at is None:
                completed_at = utc_now_naive()
            elif not isinstance(completed_at, datetime):
                raise ValueError("Execution completion completed_at must be a datetime")

            if "completed_at" not in request_values:
                request_values["completed_at"] = completed_at
            if "completed_at" not in response_values:
                response_values["completed_at"] = completed_at

            duration_ms = response_values.get("duration_ms", request_values.get("duration_ms"))
            started_at = request_row.started_at
            if duration_ms is None and isinstance(started_at, datetime):
                duration_ms = int((completed_at - started_at).total_seconds() * 1000)
            if duration_ms is not None:
                request_values["duration_ms"] = duration_ms
                response_values["duration_ms"] = duration_ms

            response_row = await active_session.get(ConversationPart, response_part_id)
            if "seq" in response_values:
                self._conversation_part_update_value("seq", response_values["seq"])
                response_seq = response_values["seq"]
            else:
                response_seq = None
            if response_row is None and response_seq is None:
                response_seq = await self._reserve_conversation_part_seq_block_in_session(
                    active_session,
                    conversation_id=request_row.conversation_id,
                    block_size=1,
                )
                response_values["seq"] = response_seq

            canonical_replay_change = self._apply_part_updates(request_row, request_values)
            terminal_status = request_values.get("status") in ("completed", "failed", "cancelled")
            if terminal_status and request_row.completed_at is None:
                request_row.completed_at = completed_at

            response_terminal_status = response_values.get("status") in (
                "completed",
                "failed",
                "cancelled",
            )
            response_row_created = response_row is None
            if response_row is not None:
                canonical_replay_change = (
                    self._apply_part_updates(response_row, response_values) or canonical_replay_change
                )
                if request_row.replaced_at is not None and response_row.replaced_at is None:
                    response_row.replaced_at = request_row.replaced_at
                    canonical_replay_change = True
                if response_terminal_status and response_row.completed_at is None:
                    response_row.completed_at = completed_at
            else:
                if not isinstance(response_seq, int):
                    raise ValueError("Execution response seq must be an int")
                response_row = ConversationPart(
                    id=response_part_id,
                    conversation_id=request_row.conversation_id,
                    part_type=response_part_type_for_request(request_row.part_type),
                    seq=response_seq,
                    content=None,
                    enrichment_data=None,
                    call_id=request_row.call_id,
                    parent_call_id=request_row.parent_call_id,
                    root_call_id=request_row.root_call_id,
                    tool_name=request_row.tool_name,
                    input_data=None,
                    output_data=None,
                    error_info=None,
                    status=response_values.get("status"),
                    started_at=completed_at,
                    completed_at=None,
                    duration_ms=None,
                    replaced_at=request_row.replaced_at,
                    display_metadata={},
                    extra_metadata={},
                    feedback=None,
                    feedback_updated_at=None,
                )
                self._apply_part_updates(response_row, response_values)
                if response_terminal_status and response_row.completed_at is None:
                    response_row.completed_at = completed_at
                active_session.add(response_row)

            # Bump parent conversation's ``updated_at`` so the sidebar
            # sort + change detection see the tool completion. Tool /
            # sub-agent responses are never user-visible, so
            # ``last_message_at`` is intentionally left alone — that
            # column drives the SPA's unread blue-dot.
            history_cursor_clauses = [
                "replay_version = replay_version + 1",
            ]
            if response_row_created:
                history_cursor_clauses.append("append_seq = append_seq + 1")
            if canonical_replay_change:
                history_cursor_clauses.append("structural_version = structural_version + 1")
            await active_session.execute(
                text(
                    "UPDATE conversations "  # noqa: S608  # QRY-5: history_cursor_clauses holds only literal version-bump clauses; values are binds
                    "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
                    f"    {', '.join(history_cursor_clauses)} "
                    "WHERE id = :conversation_id"
                ),
                {"now": utc_now_naive(), "conversation_id": request_row.conversation_id},
            )

            if commit:
                await active_session.commit()
            else:
                await active_session.flush()
            return self._conversation_part_to_data(response_row)

        try:
            if session is not None:
                return await _complete(session, commit=False)
            async with self.async_session_factory() as owned_session:
                completed = await _complete(owned_session, commit=True)
            # Post-commit, and outside the session, so the pooled connection is
            # already back in the pool before the Redis wake goes out.
            if completed is not None:
                await notify_conversation_stream_changed(completed.conversation_id)
            return completed
        except SQLAlchemyError as e:
            logger.error(
                f"Failed to atomically complete execution part "
                f"request={request_part_id} response={response_part_id}: {e}"
            )
            raise

    @staticmethod
    def _conversation_parts_query(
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
        newest_first: bool = False,
        root_scope_only: bool = False,
        max_seq: int | None = None,
    ) -> Select[tuple[ConversationPart]]:
        stmt = select(ConversationPart).where(
            ConversationPart.conversation_id == conversation_id,
        )
        if not include_replaced:
            stmt = stmt.where(active_parts_filter())
        if min_seq is not None:
            # Strict greater: ``min_seq = max_covered_seq``, so
            # ``>=`` would re-return the boundary part — duplicating
            # the last summarised part in the checkpoint window and
            # always falling the rebuilder through to a full rebuild.
            stmt = stmt.where(ConversationPart.seq > min_seq)
        if max_seq is not None:
            stmt = stmt.where(ConversationPart.seq <= max_seq)
        if part_type is not None:
            stmt = stmt.where(ConversationPart.part_type == part_type)
        if part_types is not None:
            stmt = stmt.where(ConversationPart.part_type.in_(part_types))
        if root_call_id is not None:
            stmt = stmt.where(ConversationPart.root_call_id == root_call_id)
        if extra_metadata_contains is not None:
            stmt = stmt.where(ConversationPart.extra_metadata.contains(extra_metadata_contains))
        if root_scope_only:
            root_call_ids = (
                select(ConversationPart.call_id)
                .where(
                    ConversationPart.conversation_id == conversation_id,
                    ConversationPart.parent_call_id.is_(None),
                    ConversationPart.call_id.is_not(None),
                )
                .scalar_subquery()
            )
            stmt = stmt.where(
                or_(
                    ConversationPart.parent_call_id.is_(None),
                    ConversationPart.parent_call_id == ConversationPart.root_call_id,
                    ConversationPart.parent_call_id.in_(root_call_ids),
                )
            )
        if parent_call_id != "__unset__":
            if parent_call_id is None:
                stmt = stmt.where(ConversationPart.parent_call_id.is_(None))
            else:
                stmt = stmt.where(ConversationPart.parent_call_id == parent_call_id)
        if newest_first:
            stmt = stmt.order_by(
                ConversationPart.seq.desc(),
                ConversationPart.started_at.desc(),
                ConversationPart.id.desc(),
            )
        else:
            stmt = stmt.order_by(
                ConversationPart.seq,
                ConversationPart.started_at,
                ConversationPart.id,
            )
        if limit is not None:
            stmt = stmt.limit(limit)
        if offset:
            stmt = stmt.offset(offset)
        return stmt

    async def is_visible_feedback_assistant_part(self, conversation_id: str, part_id: str) -> bool:
        """Project only the target turn's root metadata, then reuse canonical timeline grouping."""
        from framework.services.timeline_service import TimelineBuilder

        # Content and tool payloads never cross this query boundary. User/background roots
        # delimit the same turns as TimelineBuilder, including compare-variant siblings.
        statement = text("""
            WITH roots AS NOT MATERIALIZED (
                SELECT id, seq, part_type, root_call_id,
                       jsonb_strip_nulls(jsonb_build_object(
                           'background', extra_metadata->'background',
                           'interaction_event_type', extra_metadata->'interaction_event_type',
                           'approval_event_type', extra_metadata->'approval_event_type'
                       )) AS extra_metadata
                FROM conversation_parts
                WHERE conversation_id=:conversation_id AND parent_call_id IS NULL
                  AND replaced_at IS NULL AND (status IS NULL OR status <> 'pending_reflection')
            ), boundaries AS NOT MATERIALIZED (
                SELECT *, part_type='user' OR (
                    part_type='agent_text'
                    AND COALESCE(extra_metadata->>'interaction_event_type',
                                 extra_metadata->>'approval_event_type', '') = ''
                    AND extra_metadata->'background' IS NOT NULL
                    AND extra_metadata->'background' NOT IN ('false'::jsonb, 'null'::jsonb, '0'::jsonb, '""'::jsonb)
                ) AS starts_turn FROM roots
            ), target AS (SELECT * FROM boundaries WHERE id=:part_id), bounds AS (
                SELECT COALESCE((SELECT seq FROM boundaries WHERE starts_turn AND seq<=target.seq
                                 ORDER BY seq DESC LIMIT 1), 0) AS first_seq,
                       COALESCE((SELECT seq FROM boundaries WHERE starts_turn AND seq>target.seq
                                 ORDER BY seq LIMIT 1),
                                9223372036854775807) AS end_seq
                FROM target
            )
            SELECT roots.* FROM roots, bounds WHERE roots.seq>=bounds.first_seq AND roots.seq<bounds.end_seq
            ORDER BY roots.seq, roots.id
        """)
        async with self.async_session_factory() as session:
            rows = (
                await session.execute(statement, {"conversation_id": conversation_id, "part_id": part_id})
            ).mappings()
            parts = [ConversationPartData(conversation_id=conversation_id, **dict(row)) for row in rows]
        return part_id in TimelineBuilder(parts, []).visible_assistant_part_ids()

    async def get_conversation_parts(
        self,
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
        max_seq: int | None = None,
        part_ids: Collection[str] | None = None,
        hydrate_trace_payloads: bool = True,
        newest_first: bool = False,
        root_scope_only: bool = False,
        session: AsyncSession | None = None,
    ) -> list[ConversationPartData]:
        """Get conversation parts ordered by seq (descending when ``newest_first``).

        Args:
            conversation_id: The conversation ID.
            parent_call_id: If "__unset__" (default), return all parts.
                If None, return only root-level parts (parent_call_id IS NULL).
                If a string, return parts with that specific parent_call_id.
            limit: Max number of parts to return. `None` returns all parts.
            offset: Offset for pagination.
            min_seq: If provided, only return parts with seq > min_seq
                (strict greater, matching the ``DatabaseBackend`` contract
                and the "parts newer than what's cached" semantics the
                history rebuilder and memory-checkpoint callers expect).
            max_seq: If provided, include only parts at or before this sequence.
            part_type: If provided, only return parts with this exact type.
            part_types: If provided, only return parts whose type is in this set.
            root_call_id: If provided, only return parts for this root call.
            hydrate_trace_payloads: Load diagnostic phase payloads. LLM replay
                retains the lightweight rows for sequence accounting but skips
                their unused compressed payloads.
            include_replaced: If true, bypass the active-view filter and
                return rows whose turn has been superseded. Cancellation
                cares about runtime execution state regardless of UI
                visibility — replaced rows still in ``running`` /
                ``processing`` need their cancel tokens flipped.
            root_scope_only: If true, return only root parts and the direct
                children of root executions — the scope the root history
                rebuilder replays — excluding nested sub-agent internals.
        """

        async def _load_parts(db_session: AsyncSession) -> list[ConversationPartData]:
            stmt = self._conversation_parts_query(
                conversation_id,
                parent_call_id=parent_call_id,
                limit=limit,
                offset=offset,
                min_seq=min_seq,
                max_seq=max_seq,
                part_type=part_type,
                part_types=part_types,
                root_call_id=root_call_id,
                extra_metadata_contains=extra_metadata_contains,
                include_replaced=include_replaced,
                newest_first=newest_first,
                root_scope_only=root_scope_only,
            )
            if part_ids is not None:
                stmt = stmt.where(
                    ConversationPart.id == any_(bindparam("recovery_part_ids", list(part_ids), type_=ARRAY(String)))
                )
            if omit_summarized_tool_output:
                # The cached summary renders in place of these outputs, which can hold every
                # row of a dataset; never transfer them for summary-only readers.
                summarized = (
                    func.jsonb_typeof(ConversationPart.extra_metadata[CACHED_TOOL_RESULT_KEY]["summary"]) == "object"
                )
                visible_stmt = stmt.add_columns(
                    case((summarized, None), else_=ConversationPart.output_data).label("visible_output_data")
                ).options(defer(ConversationPart.output_data))
                parts = []
                for part, visible_output_data in (await db_session.execute(visible_stmt)).all():
                    set_committed_value(part, "output_data", visible_output_data)
                    parts.append(part)
            else:
                parts = (await db_session.execute(stmt)).scalars().all()
            part_data = [self._conversation_part_to_data(p) for p in parts]
            if hydrate_trace_payloads:
                return await self._hydrate_trace_phase_payloads(db_session, part_data)
            return part_data

        try:
            if session is not None:
                from framework.database.connection import require_canonical_tenant_session

                await require_canonical_tenant_session(session)
                return await _load_parts(session)
            async with self.async_session_factory() as owned_session:
                return await _load_parts(owned_session)
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation parts for {conversation_id}: {e}")
            raise

    async def count_scope_execution_requests_by_status(
        self,
        conversation_id: str,
        parent_call_id: str,
    ) -> dict[str, int]:
        """Count the tool and sub-agent calls made directly in one execution scope, by status, in one query."""
        async with self.async_session_factory() as session:
            result = await session.execute(
                select(ConversationPart.status, func.count())
                .where(
                    ConversationPart.conversation_id == conversation_id,
                    ConversationPart.parent_call_id == parent_call_id,
                    ConversationPart.part_type.in_(("tool_request", "sub_agent_request")),
                    active_parts_filter(),
                )
                .group_by(ConversationPart.status)
            )
            return {str(status): int(count) for status, count in result.all()}

    async def get_first_conversation_part_contents(
        self,
        conversation_ids: Collection[str],
        *,
        part_type: str,
        extra_metadata_contains: dict[str, Any],
        content_limit: int,
    ) -> dict[str, str | None]:
        """Return the earliest matching active part content for each conversation in one query."""
        if not conversation_ids:
            return {}
        if content_limit < 1:
            raise ValueError("content_limit must be positive")

        async with self.async_session_factory() as session:
            ranked_parts = (
                select(
                    ConversationPart.conversation_id.label("conversation_id"),
                    func.left(ConversationPart.content, content_limit).label("content"),
                    func.row_number()
                    .over(
                        partition_by=ConversationPart.conversation_id,
                        order_by=(
                            ConversationPart.seq,
                            ConversationPart.started_at,
                            ConversationPart.id,
                        ),
                    )
                    .label("part_rank"),
                )
                .where(
                    ConversationPart.conversation_id.in_(conversation_ids),
                    active_parts_filter(),
                    ConversationPart.part_type == part_type,
                    ConversationPart.extra_metadata.contains(extra_metadata_contains),
                )
                .subquery("first_conversation_parts")
            )
            result = await session.execute(
                select(ranked_parts.c.conversation_id, ranked_parts.c.content).where(ranked_parts.c.part_rank == 1)
            )
            return {str(conversation_id): content for conversation_id, content in result.all()}

    async def get_conversation_parts_around_seqs(
        self,
        conversation_id: str,
        anchor_seqs: Collection[int],
        *,
        radius: int,
        parent_call_id: str | None = None,
    ) -> list[ConversationPartData]:
        """Load the visible message parts within ``radius`` positions of any anchor, in one statement.

        Positions count visible user/assistant/tool parts in seq order, so a
        hidden or non-message part never shrinks a window. Overlapping windows
        share rows; the result is ordered by seq.
        """
        if radius < 0:
            raise ValueError("radius must be non-negative")
        if not anchor_seqs:
            return []
        conditions = [
            ConversationPart.conversation_id == conversation_id,
            active_parts_filter(),
            *visible_message_flag_predicates(),
            ConversationPart.part_type.in_(
                {
                    "user",
                    AGENT_TEXT_PART_TYPE,
                    *EXECUTION_REQUEST_PART_TYPES,
                    *EXECUTION_RESPONSE_PART_TYPES,
                }
            ),
        ]
        if parent_call_id is not None:
            conditions.append(ConversationPart.parent_call_id == parent_call_id)
        order = (ConversationPart.seq, ConversationPart.started_at, ConversationPart.id)
        visible = (
            select(
                ConversationPart.id.label("part_id"),
                ConversationPart.seq.label("seq"),
                func.row_number().over(order_by=order).label("position"),
            )
            .where(*conditions)
            .cte("visible_parts")
        )
        anchors = select(visible.c.position).where(visible.c.seq.in_(sorted(set(anchor_seqs)))).cte("anchor_positions")
        near_anchor = (
            select(anchors.c.position).where(func.abs(anchors.c.position - visible.c.position) <= radius).exists()
        )
        statement = (
            select(ConversationPart)
            .join(visible, visible.c.part_id == ConversationPart.id)
            .where(near_anchor)
            .order_by(*order)
        )
        try:
            async with self.async_session_factory() as session:
                parts = (await session.execute(statement)).scalars().all()
                part_data = [self._conversation_part_to_data(part) for part in parts]
                return await self._hydrate_trace_phase_payloads(session, part_data)
        except SQLAlchemyError as e:
            logger.error(
                "Failed to load bounded conversation windows",
                event="conversation_recall.window_query_failed",
                data={
                    "conversation_id": conversation_id,
                    "anchor_count": len(anchor_seqs),
                    "error_type": type(e).__name__,
                },
            )
            raise

    async def get_latest_root_user_part_before_seq(
        self,
        conversation_id: str,
        before_seq: int,
    ) -> ConversationPartData | None:
        """Get the latest visible root user part before ``before_seq``."""
        statement = (
            select(ConversationPart)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.seq < before_seq,
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.part_type == "user",
                active_parts_filter(),
                *visible_message_flag_predicates(),
            )
            .order_by(ConversationPart.seq.desc(), ConversationPart.started_at.desc(), ConversationPart.id.desc())
            .limit(1)
        )
        try:
            async with self.async_session_factory() as session:
                db_part = (await session.execute(statement)).scalar_one_or_none()
                if db_part is None:
                    return None
                hydrated = await self._hydrate_trace_phase_payloads(session, [self._conversation_part_to_data(db_part)])
                return hydrated[0]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get latest root user part before seq {before_seq} in {conversation_id}: {e}")
            raise

    async def list_conversation_message_parts(
        self,
        conversation_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ConversationPartData], int]:
        """List flat user/assistant message parts with database-level pagination."""
        message_filter = and_(
            ConversationPart.conversation_id == conversation_id,
            *visible_root_message_part_filter(),
        )
        try:
            async with self.async_session_factory() as session:
                total = await session.scalar(select(func.count()).select_from(ConversationPart).where(message_filter))
                stmt = (
                    select(ConversationPart)
                    .where(message_filter)
                    .order_by(ConversationPart.seq, ConversationPart.started_at, ConversationPart.id)
                    .limit(limit)
                    .offset(offset)
                )
                result = await session.execute(stmt)
                parts = result.scalars().all()
                return [self._conversation_part_to_data(part) for part in parts], int(total or 0)
        except SQLAlchemyError as e:
            logger.error(f"Failed to list conversation messages for {conversation_id}: {e}")
            raise

    async def count_visible_root_message_parts(self, conversation_id: str) -> int:
        """Count active root user/assistant message parts visible to users."""
        message_filter = and_(
            ConversationPart.conversation_id == conversation_id,
            *visible_root_message_part_filter(),
        )
        try:
            async with self.async_session_factory() as session:
                total = await session.scalar(select(func.count()).select_from(ConversationPart).where(message_filter))
                return int(total or 0)
        except SQLAlchemyError as e:
            logger.error(f"Failed to count visible conversation messages for {conversation_id}: {e}")
            raise

    async def get_conversation_parts_stats(self, conversation_id: str) -> dict[str, Any]:
        """Get aggregate stats for a conversation's active parts in one round-trip.

        Stats describe the active conversation view: replaced parts (rows
        whose turn was superseded by a regenerate) are excluded from
        counts, max_seq, latest_time, streaming-text counts, and pending-
        execution counts. The conversation stream probe uses these stats
        to drive cursor and active-state detection, so they must reflect
        only what the user can see.
        """
        try:
            async with self.async_session_factory() as session:
                row = (
                    (
                        await session.execute(
                            text(
                                """
                            WITH active AS (
                                SELECT
                                    id,
                                    part_type,
                                    seq,
                                    started_at,
                                    status,
                                    output_data,
                                    content,
                                    extra_metadata ->> 'stream_state' AS stream_state
                                FROM conversation_parts
                                WHERE conversation_id = :conversation_id
                                  AND replaced_at IS NULL
                            ),
                            type_rows AS (
                                SELECT part_type, count(*)::int AS count, max(started_at) AS latest
                                FROM active
                                GROUP BY part_type
                            ),
                            type_summary AS (
                                SELECT
                                    COALESCE(jsonb_object_agg(part_type, count), '{}'::jsonb) AS type_counts,
                                    COALESCE(sum(count), 0)::int AS total,
                                    max(latest) AS latest_time
                                FROM type_rows
                            ),
                            aggregate_summary AS (
                                SELECT
                                    max(seq) AS max_seq,
                                    count(*) FILTER (
                                        WHERE part_type = :agent_text_type
                                          AND (status = 'streaming' OR stream_state = 'streaming')
                                    )::int AS streaming_text_count,
                                    md5(COALESCE(string_agg(
                                        concat(
                                            id,
                                            CAST(:field_separator AS text),
                                            COALESCE(seq::text, ''),
                                            CAST(:field_separator AS text),
                                            COALESCE(status, ''),
                                            CAST(:field_separator AS text),
                                            COALESCE(stream_state, ''),
                                            CAST(:field_separator AS text),
                                            octet_length(COALESCE(content, ''))::text,
                                            CAST(:field_separator AS text),
                                            md5(COALESCE(content, ''))
                                        ),
                                        CAST(:row_separator AS text)
                                        ORDER BY seq ASC, id ASC
                                    ) FILTER (
                                        WHERE part_type = :agent_text_type
                                          AND (status = 'streaming' OR stream_state = 'streaming')
                                    ), '')) AS streaming_text_signature,
                                    count(*) FILTER (
                                        WHERE part_type = ANY(CAST(:execution_request_types AS text[]))
                                          AND status = ANY(CAST(:pending_statuses AS text[]))
                                    )::int AS pending_execution_count
                                FROM active
                            ),
                            pending_summary AS (
                                SELECT COALESCE(jsonb_agg(
                                    jsonb_build_object(
                                        'id', id,
                                        'seq', seq,
                                        'status', status,
                                        'output_data', output_data
                                    )
                                    ORDER BY seq IS NULL, seq ASC, id ASC
                                ) FILTER (
                                    WHERE part_type = ANY(CAST(:execution_request_types AS text[]))
                                      AND status = ANY(CAST(:pending_statuses AS text[]))
                                ), '[]'::jsonb) AS pending_rows
                                FROM active
                            )
                            SELECT
                                type_summary.type_counts,
                                type_summary.total,
                                type_summary.latest_time,
                                aggregate_summary.max_seq,
                                aggregate_summary.streaming_text_count,
                                aggregate_summary.streaming_text_signature,
                                aggregate_summary.pending_execution_count,
                                pending_summary.pending_rows,
                                ("""  # noqa: S608  # QRY-5: PENDING_ROOT_WAKE_SQL is a module SQL constant; conversation_id is bound
                                + PENDING_ROOT_WAKE_SQL
                                + """) AS pending_collaboration
                            FROM type_summary
                            CROSS JOIN aggregate_summary
                            CROSS JOIN pending_summary
                            """
                            ),
                            {
                                "conversation_id": conversation_id,
                                "agent_text_type": AGENT_TEXT_PART_TYPE,
                                "execution_request_types": list(EXECUTION_REQUEST_PART_TYPES),
                                "pending_statuses": list(PENDING_EXECUTION_STATUSES),
                                "field_separator": CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
                                "row_separator": CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
                            },
                        )
                    )
                    .mappings()
                    .one()
                )

                type_counts = {
                    str(part_type): int(count)
                    for part_type, count in (row["type_counts"] or {}).items()
                    if part_type is not None
                }
                streaming_text_count = int(row["streaming_text_count"] or 0)
                pending_execution_count = int(row["pending_execution_count"] or 0)
                pending_signature = None
                if pending_execution_count:
                    pending_rows = [
                        SimpleNamespace(
                            id=part.get("id"),
                            seq=part.get("seq"),
                            status=part.get("status"),
                            output_data=part.get("output_data"),
                        )
                        for part in (row["pending_rows"] or [])
                        if isinstance(part, dict)
                    ]
                    pending_signature = pending_execution_signature(pending_rows)

                return {
                    "type_counts": type_counts,
                    "total": int(row["total"] or 0),
                    "latest_time": row["latest_time"],
                    "max_seq": row["max_seq"],
                    "streaming_text_count": streaming_text_count,
                    "streaming_text_signature": row["streaming_text_signature"] if streaming_text_count else None,
                    "pending_execution_count": pending_execution_count,
                    "pending_execution_signature": pending_signature,
                    "pending_collaboration": row["pending_collaboration"],
                }
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation parts stats for {conversation_id}: {e}")
            raise

    async def has_pending_root_wake(self, conversation_id: str) -> bool:
        async with self.async_session_factory() as session:
            return bool(
                await session.scalar(text("SELECT " + PENDING_ROOT_WAKE_SQL), {"conversation_id": conversation_id})
            )

    async def get_conversation_stream_change_token(
        self, conversation_id: str, *, recovery_snapshot: str | None = None
    ) -> dict[str, Any] | None:
        """Return cheap scalar fields that change when stream change state may need a refresh."""
        from framework.database._conversation_recovery_mixin import RECOVERY_CHANGE_IDS_SQL

        recovery_changed_sql = (
            ", EXISTS (" + RECOVERY_CHANGE_IDS_SQL + ") AS recovery_changed " if recovery_snapshot is not None else " "
        )
        try:
            async with self.async_session_factory() as session:
                row = (
                    (
                        await session.execute(
                            text(
                                "SELECT c.replay_version, c.updated_at, "  # noqa: S608  # QRY-5: RECOVERY_CHANGE_IDS_SQL module constant
                                "       (SELECT cr.updated_at FROM conversation_runs cr "
                                "        WHERE cr.conversation_id = c.id "
                                "        ORDER BY cr.updated_at DESC, cr.id DESC LIMIT 1) AS runs_updated_at, "
                                "       (SELECT max(cm.updated_at) FROM conversation_markers cm "
                                "        WHERE cm.conversation_id = c.id) AS markers_updated_at, "
                                "("
                                + PENDING_ROOT_WAKE_SQL
                                + ") AS pending_collaboration"
                                + recovery_changed_sql
                                + "FROM conversations c WHERE c.id = :conversation_id"
                            ),
                            {
                                "conversation_id": conversation_id,
                                **({"snapshot": recovery_snapshot} if recovery_snapshot is not None else {}),
                            },
                        )
                    )
                    .mappings()
                    .first()
                )
                return dict(row) if row is not None else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation stream change token for {conversation_id}: {e}")
            raise

    async def get_cancelled_call_roots(self, call_ids: list[str]) -> dict[str, tuple[str, str]]:
        """Resolve registry handles in one narrow query. A reused handle cannot select a conversation."""
        if not call_ids:
            return {}
        async with self.async_session_factory() as session:
            result = await session.execute(
                select(ConversationPart.call_id, ConversationPart.conversation_id, ConversationPart.root_call_id)
                .where(ConversationPart.call_id.in_(call_ids))
                .distinct()
            )
            matches: dict[str, set[tuple[str, str | None]]] = {}
            for call_id, conversation_id, root in result:
                matches.setdefault(call_id, set()).add((conversation_id, root))
        roots: dict[str, tuple[str, str]] = {}
        for call_id, candidates in matches.items():
            if len(candidates) == 1:
                conversation_id, root = next(iter(candidates))
                if root is not None:
                    roots[call_id] = conversation_id, root
            else:
                logger.warning(
                    "Cancelled handle has ambiguous conversation ancestry",
                    event="cancelled_call_conversation_ambiguous",
                    data={"call_id": call_id},
                )
        return roots

    async def get_parts_by_call_id(self, call_id: str) -> list[ConversationPartData]:
        """Get parts produced within a given call_id scope ordered by seq ASC."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.call_id == call_id,
                    )
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.id,
                    )
                )
                result = await session.execute(stmt)
                parts = result.scalars().all()
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get parts by call_id {call_id}: {e}")
            raise

    async def get_execution_part_by_call_id(
        self,
        conversation_id: str,
        call_id: str,
        part_types: Collection[str],
        *,
        include_replaced: bool = False,
    ) -> ConversationPartData | None:
        """Get the part of one of ``part_types`` for a call_id scoped to one conversation.

        Only active parts match unless ``include_replaced`` is set, in which case
        an active part still wins over a replaced one. The executor emits one
        request and at most one terminal response per tool_call_id; the
        deterministic order keeps legacy duplicate active rows from returning an
        arbitrary match.
        """
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        *(() if include_replaced else (active_parts_filter(),)),
                        ConversationPart.call_id == call_id,
                        ConversationPart.part_type.in_(tuple(part_types)),
                    )
                    .order_by(
                        ConversationPart.replaced_at.is_(None).desc(),
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.id,
                    )
                    .limit(1)
                )
                result = await session.execute(stmt)
                part = result.scalar_one_or_none()
                return self._conversation_part_to_data(part) if part is not None else None
        except SQLAlchemyError as e:
            logger.error(
                f"Failed to get execution part by call_id {call_id} conversation {conversation_id} "
                f"part_types {sorted(part_types)}: {e}"
            )
            raise

    async def get_execution_responses_by_cache_id(
        self, conversation_id: str, cache_id: str
    ) -> list[ConversationPartData]:
        """Find an issued alias, retaining replacement evidence and detecting ambiguous active owners.

        Active rows sort first: two rows suffice to distinguish one active owner,
        multiple active owners, a replaced-only alias, and an alias not yet durable.
        """
        async with self.async_session_factory() as session:
            result = await session.execute(
                select(ConversationPart)
                .where(
                    ConversationPart.conversation_id == conversation_id,
                    ConversationPart.part_type.in_(tuple(EXECUTION_RESPONSE_PART_TYPES)),
                    ConversationPart.extra_metadata.op("?")(CACHED_TOOL_RESULT_KEY),
                    ConversationPart.extra_metadata[CACHED_TOOL_RESULT_KEY]["cache_id"].astext == cache_id,
                )
                .order_by(
                    ConversationPart.replaced_at.is_(None).desc(),
                    ConversationPart.seq,
                    ConversationPart.started_at,
                    ConversationPart.id,
                )
                .limit(2)
            )
            return [self._conversation_part_to_data(part) for part in result.scalars()]

    @staticmethod
    def _finished_sub_agent_invocations_stmt(
        conversation_id: str, tool_name: str, before_seq: int
    ) -> Select[tuple[str]]:
        """Select call_ids of finished prior invocations of a named sub-agent.

        Only completed, failed or cancelled invocations contribute prior memory,
        so a still-running same-named sibling's delegated task, injected parent
        messages and in-flight tool calls never leak into a new invocation.
        Replaced invocations are excluded so a regenerate that supersedes a
        sub-agent invocation does not leak its history into the next call.
        """
        return (
            select(ConversationPart.call_id)
            .where(
                ConversationPart.conversation_id == conversation_id,
                active_parts_filter(),
                ConversationPart.part_type == "sub_agent_request",
                ConversationPart.tool_name == tool_name,
                ConversationPart.seq < before_seq,
                ConversationPart.status.notin_(PENDING_EXECUTION_STATUSES),
            )
            .order_by(
                ConversationPart.seq,
                ConversationPart.started_at,
                ConversationPart.id,
            )
        )

    async def get_finished_sub_agent_invocation_call_ids(
        self,
        conversation_id: str,
        tool_name: str,
        before_seq: int,
    ) -> list[str]:
        """Return the sorted call_ids of finished prior invocations of a named sub-agent."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    self._finished_sub_agent_invocations_stmt(conversation_id, tool_name, before_seq)
                )
                return sorted(result.scalars().all())
        except SQLAlchemyError as e:
            logger.error(f"Failed to get finished sub-agent invocations for {tool_name} in {conversation_id}: {e}")
            raise

    async def get_sub_agent_history_parts(
        self,
        conversation_id: str,
        tool_name: str,
        before_seq: int,
        *,
        min_seq: int | None = None,
    ) -> list[ConversationPartData]:
        """Get parts from finished previous invocations of a named sub-agent in a conversation.

        Finds the finished prior sub_agent invocations with the given tool_name,
        then loads children before the same seq cutoff (parts whose
        parent_call_id is one of those sub-agent call_ids), ordered by seq.
        Used to construct scoped sub-agent memory.
        """
        try:
            async with self.async_session_factory() as session:
                sub_agent_stmt = self._finished_sub_agent_invocations_stmt(conversation_id, tool_name, before_seq)
                # Replaced children are filtered for the same reason as the
                # replaced invocations.
                children_stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        active_parts_filter(),
                        ConversationPart.parent_call_id.in_(sub_agent_stmt),
                        ConversationPart.seq < before_seq,
                    )
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.id,
                    )
                )
                if min_seq is not None:
                    children_stmt = children_stmt.where(ConversationPart.seq > min_seq)
                result = await session.execute(children_stmt)
                parts = result.scalars().all()
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get sub-agent history for {tool_name} in {conversation_id}: {e}")
            raise

    async def get_pending_conversation_inputs(
        self,
        conversation_id: str,
        parent_call_id: str,
        exclude_part_ids: set[str] | None = None,
    ) -> list[ConversationPartData]:
        """Read scoped incoming user messages not yet appended to the conversation.

        Historical injected rows remain readable. Rows consumed inline by the retired
        wait protocol stay excluded so claim recovery never delivers them twice.
        """
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        active_parts_filter(),
                        ConversationPart.parent_call_id == parent_call_id,
                        ConversationPart.part_type == "user",
                        or_(
                            ConversationPart.extra_metadata["message_kind"].astext == "parent_agent_message",
                            ConversationPart.extra_metadata["injected"].astext == "true",
                        ),
                        text("(extra_metadata->>'reply_consumed_inline') IS DISTINCT FROM 'true'"),
                    )
                    .order_by(ConversationPart.seq)
                )
                result = await session.execute(stmt)
                parts = result.scalars().all()
                if exclude_part_ids:
                    parts = [p for p in parts if p.id not in exclude_part_ids]
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get pending injections for {parent_call_id} in {conversation_id}: {e}")
            raise

    async def get_root_deliverable_system_event_parts_after_seq(
        self,
        conversation_id: str,
        after_seq: int,
        trigger_types: frozenset[str],
        exclude_part_ids: set[str] | None = None,
    ) -> list[ConversationPartData]:
        """Root-scope user-authored system events of ``trigger_types`` after ``after_seq``.

        Returns active ``system_event`` parts scoped to the root conversation
        (``parent_call_id IS NULL``) whose ``extra_metadata.trigger_type`` is one
        of ``trigger_types`` and whose ``seq`` is strictly greater than
        ``after_seq``, ordered by seq and excluding ``exclude_part_ids``.

        The caller passes the registry's mid-turn deliverable kinds (artifact
        actions, non-blocking question answers): user input that must reach a
        running root agent before its next model call. ``artifact_summary``
        upserts are never deliverable: they mutate in place at their original
        seq and are not new-information events.
        """
        if not trigger_types:
            raise ValueError("trigger_types must name at least one deliverable system-event trigger type")
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        active_parts_filter(),
                        ConversationPart.parent_call_id.is_(None),
                        ConversationPart.part_type == "system_event",
                        ConversationPart.seq > after_seq,
                        ConversationPart.extra_metadata["trigger_type"].astext.in_(sorted(trigger_types)),
                    )
                    .order_by(ConversationPart.seq)
                )
                result = await session.execute(stmt)
                parts = result.scalars().all()
                if exclude_part_ids:
                    parts = [p for p in parts if p.id not in exclude_part_ids]
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get deliverable system events after seq {after_seq} in {conversation_id}: {e}")
            raise

    async def get_latest_conversation_part_by_id_prefix(
        self,
        conversation_id: str,
        id_prefix: str,
    ) -> ConversationPartData | None:
        """Newest part in a conversation whose id starts with ``id_prefix``.

        The caller owns the id scheme; this only knows that ids are prefixed and
        that "newest" means highest ``seq``. Reads walk the
        ``(conversation_id, seq)`` index backwards and stop at the first match,
        so the cost is the distance from the tail to that part, not the size of
        the conversation.
        """
        statement = (
            select(ConversationPart)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.id.startswith(id_prefix),
            )
            .order_by(ConversationPart.seq.desc())
            .limit(1)
        )
        try:
            async with self.async_session_factory() as session:
                db_part = (await session.execute(statement)).scalars().first()
        except SQLAlchemyError as e:
            logger.error(f"Failed to read latest conversation part with prefix {id_prefix!r}: {e}")
            raise
        return self._conversation_part_to_data(db_part) if db_part is not None else None

    async def get_completed_follow_up_root_call_id(
        self, conversation_id: str, seed_part_id: str, original_root_call_id: str | None
    ) -> str | None:
        """Find one completed final response across the durable attempts of a hidden seed."""
        attempts = select(ConversationRun.root_call_id).where(
            ConversationRun.conversation_id == conversation_id,
            ConversationRun.message_id == seed_part_id,
        )
        roots = ConversationPart.root_call_id.in_(attempts)
        if original_root_call_id is not None:
            roots = or_(roots, ConversationPart.root_call_id == original_root_call_id)
        statement = (
            select(ConversationPart.root_call_id)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.part_type == AGENT_TEXT_PART_TYPE,
                ConversationPart.extra_metadata["final_response"].astext == "true",
                or_(
                    ConversationPart.status == "completed",
                    and_(ConversationPart.status.is_(None), ConversationPart.completed_at.is_not(None)),
                ),
                active_parts_filter(),
                roots,
            )
            .order_by(ConversationPart.seq.desc(), ConversationPart.id.desc())
            .limit(1)
        )
        async with self.async_session_factory() as session:
            return (await session.execute(statement)).scalar_one_or_none()

    async def get_conversation_part(
        self,
        part_id: str,
        *,
        conversation_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Fetch a single conversation part, optionally scoped to a conversation."""
        statement = select(ConversationPart).where(ConversationPart.id == part_id)
        if conversation_id is not None:
            statement = statement.where(ConversationPart.conversation_id == conversation_id)

        try:
            if session is not None:
                db_part = (await session.execute(statement)).scalar_one_or_none()
                if db_part is None:
                    return None
                hydrated = await self._hydrate_trace_phase_payloads(session, [self._conversation_part_to_data(db_part)])
                return hydrated[0]
            async with self.async_session_factory() as db_session:
                db_part = (await db_session.execute(statement)).scalar_one_or_none()
                if db_part is None:
                    return None
                hydrated = await self._hydrate_trace_phase_payloads(
                    db_session,
                    [self._conversation_part_to_data(db_part)],
                )
                return hydrated[0]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation part {part_id}: {e}")
            raise

    async def mark_conversation_parts_replaced(
        self,
        conversation_id: str,
        from_seq: int,
        *,
        preserve_part_id: str | None = None,
        clear_metadata_keys: Sequence[str] = (),
    ) -> list[tuple[str, str | None]]:
        """Mark active parts at or above ``from_seq`` as replaced.

        Returns ``(part_id, call_id)`` for each part this call flipped to
        ``replaced_at`` (an empty list when nothing matched); ``call_id`` is
        ``None`` for parts that carry no agent call (e.g. user messages). The
        caller needs BOTH: artifacts are stamped with either the producing
        ``call_id`` (streamed/tool artifacts) or the replaced part's own row id
        (internal-tool artifacts keyed by the user-message part id), so it drives
        any artifacts those parts produced to a terminal status — and a
        regenerated turn never leaves live artifact rows detached from an active
        text part.

        Takes a row-level ``SELECT ... FOR UPDATE`` on the conversations
        row before the cascade UPDATE so concurrent regenerates serialize
        at the conversation level (not just at the per-(conversation,
        message) request lock the API layer applies) and any in-flight
        prior-turn part inserts queue behind us. Once we commit, those
        inserts proceed and are caught by the cascade if their seq is at
        or above ``from_seq`` — their own ``replaced_at IS NULL`` guard
        sees the now-committed UPDATE in their snapshot.

        Bumps the parent conversation's ``replay_version`` so streaming
        subscribers see a probe change even when no new parts have been
        written yet. Optionally strips JSONB metadata keys (e.g. scoped
        memory checkpoints) atomically with the cascade so a regenerate that
        fails before its assistant turn lands leaves no state pointing at the
        replaced turn.
        """
        now = utc_now_naive()
        try:
            replaced_parts: list[tuple[str, str | None]] = []
            async with self.async_session_factory() as session, session.begin():
                from framework.services.response_write_fences import revoke_response_writers_in_session

                roots = list(
                    (
                        await session.execute(
                            select(ConversationPart.root_call_id)
                            .where(
                                ConversationPart.conversation_id == conversation_id,
                                ConversationPart.seq >= from_seq,
                                ConversationPart.root_call_id.is_not(None),
                                # The admitted replacement prompt already carries the new writer's root.
                                ConversationPart.id.is_distinct_from(preserve_part_id),
                                ConversationPart.replaced_at.is_(None),
                            )
                            .distinct()
                        )
                    ).scalars()
                )
                from framework.services.conversation_root_turn_service import (
                    current_root_turn,
                    fence_root_turn_transaction,
                )

                lease = current_root_turn()
                if lease is not None:
                    lease.check()
                    if lease.authority.conversation_id != conversation_id:
                        raise ValueError("Truncation belongs to a different root turn")
                    await fence_root_turn_transaction(session, lease.authority)
                run_ids = list(
                    (
                        await session.execute(
                            text("""
                    SELECT r.id FROM conversation_runs r
                    JOIN conversation_parts u ON u.id=r.message_id AND u.conversation_id=r.conversation_id
                    WHERE r.conversation_id=:conversation_id AND u.part_type='user'
                      AND (u.seq>=:from_seq OR u.id=:preserve_part_id)
                      AND r.id IS DISTINCT FROM CAST(:current_run_id AS text)
                """),
                            {
                                "conversation_id": conversation_id,
                                "from_seq": from_seq,
                                "preserve_part_id": preserve_part_id,
                                "current_run_id": lease.run_id if lease is not None else None,
                            },
                        )
                    ).scalars()
                )
                await revoke_response_writers_in_session(
                    session,
                    conversation_id,
                    root_call_ids=roots,
                    run_ids=run_ids,
                )
                # Lock the conversations row after the exact retiring scopes.
                # AND in-flight part inserts on this conversation serialize
                # against the cascade.
                await session.execute(
                    text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                    {"conversation_id": conversation_id},
                )
                unsettled = await session.scalar(
                    text("""
                    SELECT EXISTS (SELECT 1 FROM conversation_parts
                    WHERE conversation_id=:conversation_id AND seq>=:from_seq
                      AND part_type IN ('tool_request','sub_agent_request')
                      AND status IN ('queued','running')
                      AND id IS DISTINCT FROM CAST(:preserve_part_id AS varchar))
                """),
                    {"conversation_id": conversation_id, "from_seq": from_seq, "preserve_part_id": preserve_part_id},
                )
                if unsettled:
                    raise ConversationTruncationBlocked(
                        "An execution in this turn has not settled; "
                        "wait for cancellation or reconcile it before retrying"
                    )
                result = await session.execute(
                    text(
                        """
                        UPDATE conversation_parts
                           SET replaced_at = :now
                         WHERE conversation_id = :conversation_id
                           AND seq >= :from_seq
                           AND replaced_at IS NULL
                           AND id IS DISTINCT FROM CAST(:preserve_part_id AS varchar)
                        RETURNING id, call_id
                        """
                    ),
                    {
                        "now": now,
                        "conversation_id": conversation_id,
                        "from_seq": int(from_seq),
                        "preserve_part_id": preserve_part_id,
                    },
                )
                replaced_parts = [
                    (str(row.id), str(row.call_id) if row.call_id is not None else None) for row in result
                ]
                rows_affected = len(replaced_parts)
                if rows_affected:
                    params: dict[str, Any] = {
                        "now": now,
                        "conversation_id": conversation_id,
                    }
                    inner_expr = "extra_metadata::jsonb"
                    for index, key in enumerate(clear_metadata_keys):
                        placeholder = f"metadata_key_{index}"
                        inner_expr = f"({inner_expr} - :{placeholder})"
                        params[placeholder] = key
                    checkpoint_base = inner_expr
                    metadata_assignment = (
                        "extra_metadata = CASE WHEN "
                        "jsonb_typeof(extra_metadata::jsonb->'llm_memory_checkpoint'->'covered_until_seq') = 'number' "
                        "AND extra_metadata::jsonb->'llm_memory_checkpoint'->'covered_until_seq' "
                        ">= to_jsonb(CAST(:from_seq AS bigint)) "
                        f"THEN jsonb_set({checkpoint_base}, '{{llm_memory_checkpoint}}', 'null'::jsonb) "
                        f"ELSE {checkpoint_base} END"
                    )
                    params["from_seq"] = from_seq
                    set_clauses = [
                        "replay_version = replay_version + 1",
                        "append_seq = append_seq + 1",
                        "structural_version = structural_version + 1",
                        "updated_at = :now",
                    ]
                    set_clauses.append(metadata_assignment)
                    update_sql = "UPDATE conversations SET " + ", ".join(set_clauses) + " WHERE id = :conversation_id"  # noqa: S608  # QRY-5: literal SET clauses; metadata keys are bind params
                    await session.execute(text(update_sql), params)
            if replaced_parts:
                await notify_conversation_stream_changed(conversation_id)
            return replaced_parts
        except SQLAlchemyError as e:
            logger.error(
                f"Failed to mark conversation parts replaced conversation_id={conversation_id} from_seq={from_seq}: {e}"
            )
            raise

    async def mark_conversation_part_replaced(self, conversation_id: str, part_id: str) -> bool:
        """Soft-remove one internal part from the active conversation view."""
        try:
            async with self.async_session_factory() as session, session.begin():
                await _fence_root_turn(session, conversation_id)
                result = await session.execute(
                    text(
                        """
                        UPDATE conversation_parts
                           SET replaced_at = :now
                         WHERE id = :part_id
                           AND conversation_id = :conversation_id
                           AND replaced_at IS NULL
                        """
                    ),
                    {
                        "now": utc_now_naive(),
                        "part_id": part_id,
                        "conversation_id": conversation_id,
                    },
                )
                replaced = (result.rowcount or 0) > 0
                if replaced:
                    await session.execute(
                        text(
                            """
                            UPDATE conversations
                               SET replay_version = replay_version + 1,
                                   append_seq = append_seq + 1,
                                   structural_version = structural_version + 1,
                                   updated_at = :now
                             WHERE id = :conversation_id
                            """
                        ),
                        {"now": utc_now_naive(), "conversation_id": conversation_id},
                    )
            if replaced:
                await notify_conversation_stream_changed(conversation_id)
            return replaced
        except SQLAlchemyError as e:
            logger.error(f"Failed to mark conversation part replaced part_id={part_id}: {e}")
            raise

    async def list_conversation_root_call_ids_with_prefix(
        self,
        *,
        conversation_id: str,
        base_root_call_id: str,
        variant_separator: str,
        session: AsyncSession | None = None,
    ) -> list[str]:
        """List active root executions that are the base handle or its variants.

        Matches exactly ``base_root_call_id`` plus ``base + separator + suffix``,
        never a mere string prefix — so a handle that happens to start with
        another handle's text is not pulled into the group.

        Handles embed ``_`` (``agent_<8hex>``) and the variant separator is
        ``__v``, every one of which LIKE would otherwise read as a
        single-character wildcard and widen the match. The caller drives the
        returned ids into a soft delete, so the literal part of the pattern is
        escaped and matched under an explicit ``ESCAPE`` clause.
        """
        async with session_scope(self, session) as session:
            rows = await session.execute(
                text(
                    """
                    SELECT DISTINCT root_call_id
                      FROM conversation_parts
                     WHERE conversation_id = :conversation_id
                       AND replaced_at IS NULL
                       AND root_call_id IS NOT NULL
                       AND (root_call_id = :base OR root_call_id LIKE :variant_pattern ESCAPE '\\')
                     ORDER BY root_call_id
                    """
                ),
                {
                    "conversation_id": conversation_id,
                    "base": base_root_call_id,
                    "variant_pattern": _escape_like_pattern(f"{base_root_call_id}{variant_separator}") + "%",
                },
            )
            return [str(row.root_call_id) for row in rows]

    async def mark_conversation_parts_replaced_by_root_call_ids(
        self,
        conversation_id: str,
        root_call_ids: Sequence[str],
    ) -> list[tuple[str, str | None]]:
        """Mark active response parts under the given root executions as replaced.

        The compare-variant counterpart to ``mark_conversation_parts_replaced``.
        Selecting a variant discards its siblings, and siblings are interleaved
        with the winner by ``seq`` — so a seq-range cascade cannot express it.
        Each variant is its own root execution, which makes ``root_call_id`` the
        natural key. The shared user prompt belongs to variant 0's root but must
        survive regardless of which answer is selected.

        Returns ``(part_id, call_id)`` for each part flipped to ``replaced_at``,
        so the caller can drive the discarded variants' artifacts to a terminal
        status exactly as the regenerate path does.

        Takes the same conversations-row ``SELECT ... FOR UPDATE`` as the
        regenerate cascade so a select racing a regenerate (or an in-flight part
        insert) serializes at the conversation level, and bumps the same version
        counters so streaming subscribers observe the change.
        """
        if not root_call_ids:
            return []
        try:
            replaced_parts: list[tuple[str, str | None]] = []
            async with self.async_session_factory() as session, session.begin():
                from framework.services.response_write_fences import revoke_response_writers_in_session

                await revoke_response_writers_in_session(session, conversation_id, root_call_ids=list(root_call_ids))
                await session.execute(
                    text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                    {"conversation_id": conversation_id},
                )
                replaced_parts = await self._replace_response_roots_in_session(session, conversation_id, root_call_ids)
            if replaced_parts:
                await notify_conversation_stream_changed(conversation_id)
            return replaced_parts
        except SQLAlchemyError as e:
            logger.error(
                f"Failed to mark conversation parts replaced by root_call_ids "
                f"conversation_id={conversation_id} root_call_ids={list(root_call_ids)}: {e}"
            )
            raise

    async def _replace_response_roots_in_session(
        self, session: AsyncSession, conversation_id: str, root_call_ids: Sequence[str]
    ) -> list[tuple[str, str | None]]:
        now = utc_now_naive()
        result = await session.execute(
            text(
                """
                UPDATE conversation_parts
                   SET replaced_at = :now
                 WHERE conversation_id = :conversation_id
                   AND root_call_id = ANY(:root_call_ids)
                   AND part_type <> 'user'
                   AND replaced_at IS NULL
                RETURNING id, call_id
                """
            ),
            {
                "now": now,
                "conversation_id": conversation_id,
                "root_call_ids": list(root_call_ids),
            },
        )
        replaced_parts = [(str(row.id), str(row.call_id) if row.call_id is not None else None) for row in result]
        if replaced_parts:
            await session.execute(
                text(
                    """
                    UPDATE conversations
                       SET replay_version = replay_version + 1,
                           append_seq = append_seq + 1,
                           structural_version = structural_version + 1,
                           updated_at = :now
                     WHERE id = :conversation_id
                    """
                ),
                {"now": now, "conversation_id": conversation_id},
            )
        return replaced_parts

    async def select_conversation_compare_variant(
        self, conversation_id: str, kept_root_call_id: str, *, selector_user_id: str
    ) -> tuple[list[str], list[tuple[str, str | None]], SelectedResponseWriter | None]:
        from framework.batch.subtree_cancellation import (
            enqueue_response_stops_in_session,
            schedule_subtree_cancellation,
        )
        from framework.database.base import COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR
        from framework.database.connection import resolved_tenant_name
        from framework.execution.runtime_partition import current_runtime_scope_partition
        from framework.services.access_control_service import require_conversation_access
        from framework.services.response_write_fences import select_response_writer_in_session

        tenant_id = resolved_tenant_name()
        pending_stops: list[tuple[str, dict[str, Any]]] = []
        async with self.async_session_factory() as session, session.begin():
            writer = await select_response_writer_in_session(session, conversation_id, kept_root_call_id)
            roots = (
                list(writer.response_root_call_ids)
                if writer is not None
                else await self.list_conversation_root_call_ids_with_prefix(
                    conversation_id=conversation_id,
                    base_root_call_id=compare_variant_group(kept_root_call_id),
                    variant_separator=COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR,
                    session=session,
                )
            )
            await session.execute(text("SELECT id FROM conversations WHERE id=:id FOR UPDATE"), {"id": conversation_id})
            await require_conversation_access(
                conversation_id, selector_user_id, required_access_level="editor", session=session
            )
            if kept_root_call_id not in roots:
                raise ValueError("Selected compare response does not exist in this conversation")
            if writer is not None and writer.cancellation_handles:
                pending_stops = await enqueue_response_stops_in_session(
                    session,
                    selected=writer,
                    conversation_id=conversation_id,
                    selector_user_id=selector_user_id,
                    tenant_id=tenant_id,
                    scope_partition_key=current_runtime_scope_partition(),
                )
            discarded = [root for root in roots if root != kept_root_call_id]
            replaced = await self._replace_response_roots_in_session(session, conversation_id, discarded)
        for job_id, request_payload in pending_stops:
            assert writer is not None
            try:
                schedule_subtree_cancellation(job_id, request_payload, tenant_id=tenant_id, user_id=writer.actor_id)
            except Exception as exc:  # noqa: BLE001 — the committed queued job retains delivery ownership
                logger.warning(
                    "Response Stop wake was not confirmed; its durable job is retained",
                    event="compare_selection.stop_wake_unavailable",
                    data={"conversation_id": conversation_id, "job_id": job_id, "error_type": type(exc).__name__},
                )
        if replaced:
            await notify_conversation_stream_changed(conversation_id)
        return roots, replaced, writer

    def _conversation_part_to_data(self, db_part: ConversationPart) -> ConversationPartData:
        return ConversationPartData(
            id=db_part.id,
            conversation_id=db_part.conversation_id,
            part_type=db_part.part_type,
            seq=db_part.seq,
            content=db_part.content,
            enrichment_data=db_part.enrichment_data,
            call_id=db_part.call_id,
            parent_call_id=db_part.parent_call_id,
            root_call_id=db_part.root_call_id,
            tool_name=db_part.tool_name,
            input_data=db_part.input_data,
            output_data=db_part.output_data,
            error_info=db_part.error_info,
            status=db_part.status,
            started_at=db_part.started_at,
            completed_at=db_part.completed_at,
            duration_ms=db_part.duration_ms,
            replaced_at=db_part.replaced_at,
            display_metadata=db_part.display_metadata,
            extra_metadata=db_part.extra_metadata,
            feedback=db_part.feedback,
            feedback_updated_at=db_part.feedback_updated_at,
        )
