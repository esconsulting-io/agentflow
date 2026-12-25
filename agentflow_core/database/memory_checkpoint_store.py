"""Atomic memory checkpoints, tool-result eviction watermarks and dispatch timing."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


@dataclass(frozen=True, slots=True)
class MemoryCheckpointStore:
    db: PostgreSQLSessionPool
    fence_writer: Callable[[AsyncSession, str], Awaitable[None]]

    async def compare_and_set_memory_checkpoint(
        self,
        conversation_id: str,
        checkpoint: JsonObject,
        expected_updated_at: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Atomically compare-and-set the llm_memory_checkpoint inside conversation metadata."""
        checkpoint_json = json.dumps(checkpoint)
        try:
            async with write_scope(self.db, session) as scoped:
                await self.fence_writer(scoped, conversation_id)
                stmt = text(
                    """
                    UPDATE conversations
                    SET extra_metadata = (
                        jsonb_set(
                            COALESCE(extra_metadata::jsonb, '{}'::jsonb),
                            '{llm_memory_checkpoint}',
                            CAST(:checkpoint_json AS jsonb),
                            true
                        )
                    )::jsonb,
                    updated_at = :updated_at
                    WHERE id = :conversation_id
                      AND (
                        (
                            CAST(:expected_updated_at AS text) IS NULL
                            AND COALESCE(
                                jsonb_typeof(
                                    COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> 'llm_memory_checkpoint'
                                ),
                                'null'
                            ) = 'null'
                        )
                        OR (
                            CAST(:expected_updated_at AS text) IS NOT NULL
                            AND COALESCE(
                                extra_metadata::jsonb -> 'llm_memory_checkpoint' ->> 'updated_at', ''
                            ) = CAST(:expected_updated_at AS text)
                        )
                      )
                    RETURNING id
                    """
                )
                result = await scoped.execute(
                    stmt,
                    {
                        "conversation_id": conversation_id,
                        "checkpoint_json": checkpoint_json,
                        "expected_updated_at": expected_updated_at,
                        "updated_at": utc_now_aware(),
                    },
                )
                row = result.first()
            if row is not None and session is None:
                await notify_conversation_stream_changed(conversation_id)
            return row is not None
        except SQLAlchemyError as e:
            e.add_note(f"Failed CAS update for memory checkpoint conversation_id={conversation_id}")
            raise

    async def compare_and_set_scoped_memory_checkpoint(
        self,
        conversation_id: str,
        scope_key: str,
        checkpoint: JsonObject,
        expected_updated_at: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Atomically compare-and-set one scoped memory checkpoint inside conversation metadata."""
        checkpoint_json = json.dumps(checkpoint)
        try:
            async with write_scope(self.db, session) as scoped:
                await self.fence_writer(scoped, conversation_id)
                stmt = text(
                    """
                    UPDATE conversations
                    SET extra_metadata = (
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                        || jsonb_build_object(
                            'llm_scoped_memory_checkpoints',
                            COALESCE(
                                extra_metadata::jsonb -> 'llm_scoped_memory_checkpoints',
                                '{}'::jsonb
                            )
                            || jsonb_build_object(CAST(:scope_key AS text), CAST(:checkpoint_json AS jsonb))
                        )
                    )::jsonb,
                    updated_at = :updated_at
                    WHERE id = :conversation_id
                      AND (
                        (
                            CAST(:expected_updated_at AS text) IS NULL
                            AND COALESCE(
                                jsonb_typeof(
                                    COALESCE(
                                        extra_metadata::jsonb -> 'llm_scoped_memory_checkpoints',
                                        '{}'::jsonb
                                    ) -> CAST(:scope_key AS text)
                                ),
                                'null'
                            ) = 'null'
                        )
                        OR (
                            CAST(:expected_updated_at AS text) IS NOT NULL
                            AND COALESCE(
                                extra_metadata::jsonb
                                    -> 'llm_scoped_memory_checkpoints'
                                    -> CAST(:scope_key AS text)
                                    ->> 'updated_at',
                                ''
                            ) = CAST(:expected_updated_at AS text)
                        )
                      )
                    RETURNING id
                    """
                )
                result = await scoped.execute(
                    stmt,
                    {
                        "conversation_id": conversation_id,
                        "scope_key": scope_key,
                        "checkpoint_json": checkpoint_json,
                        "expected_updated_at": expected_updated_at,
                        "updated_at": utc_now_aware(),
                    },
                )
                row = result.first()
            if row is not None and session is None:
                await notify_conversation_stream_changed(conversation_id)
            return row is not None
        except SQLAlchemyError as e:
            e.add_note(f"Failed CAS update for scoped memory checkpoint conversation_id={conversation_id}")
            raise

    async def advance_tool_result_eviction_watermark(
        self, conversation_id: str, scope_key: str | None, through_seq: int, *, session: AsyncSession | None = None
    ) -> None:
        """Raise one history scope's tool-result eviction watermark to at least ``through_seq``.

        The root scope stores an integer under ``llm_tool_result_evicted_through_seq``; a
        delegated scope stores it under ``llm_scoped_tool_result_evicted_through_seq[scope_key]``.
        ``GREATEST`` keeps the watermark monotonic when two writers race.
        """
        if type(through_seq) is not int:
            raise TypeError("through_seq must be an int")
        if scope_key is None:
            stmt = text(
                """
                UPDATE conversations
                SET extra_metadata = COALESCE(extra_metadata::jsonb, '{}'::jsonb) || jsonb_build_object(
                    'llm_tool_result_evicted_through_seq',
                    GREATEST(
                        COALESCE(
                            (extra_metadata::jsonb ->> 'llm_tool_result_evicted_through_seq')::bigint,
                            CAST(:seq AS bigint)
                        ),
                        CAST(:seq AS bigint)
                    )
                )
                WHERE id = :conversation_id
                RETURNING id
                """
            )
        else:
            stmt = text(
                """
                UPDATE conversations
                SET extra_metadata = COALESCE(extra_metadata::jsonb, '{}'::jsonb) || jsonb_build_object(
                    'llm_scoped_tool_result_evicted_through_seq',
                    COALESCE(extra_metadata::jsonb -> 'llm_scoped_tool_result_evicted_through_seq', '{}'::jsonb)
                    || jsonb_build_object(
                        CAST(:scope_key AS text),
                        GREATEST(
                            COALESCE(
                                (
                                    extra_metadata::jsonb
                                        -> 'llm_scoped_tool_result_evicted_through_seq'
                                        ->> CAST(:scope_key AS text)
                                )::bigint,
                                CAST(:seq AS bigint)
                            ),
                            CAST(:seq AS bigint)
                        )
                    )
                )
                WHERE id = :conversation_id
                RETURNING id
                """
            )
        try:
            async with write_scope(self.db, session) as session:
                await self.fence_writer(session, conversation_id)
                result = await session.execute(
                    stmt, {"conversation_id": conversation_id, "scope_key": scope_key, "seq": through_seq}
                )
                if result.first() is None:
                    raise LookupError(f"Conversation {conversation_id} does not exist")
        except SQLAlchemyError as e:
            e.add_note(f"Failed to advance tool-result eviction watermark conversation_id={conversation_id}")
            raise

    async def seconds_since_last_model_dispatch(
        self, conversation_id: str, model_name: str, *, session: AsyncSession | None = None
    ) -> float | None:
        """Seconds, on the database clock, since this conversation last dispatched a request to ``model_name``.

        Preparation is not dispatch permission. Retain admitted requests and
        uncertain/settled outcomes; a proven no-spend rejection cannot keep a
        provider cache warm, even if its HTTP request reached the provider.
        """
        async with session_scope(self.db, session) as scoped:
            return await scoped.scalar(
                text(
                    """
                    SELECT EXTRACT(EPOCH FROM now() - max(created_at))::float8
                    FROM provider_attempt_evidence
                    WHERE evidence #>> '{dispatch_evidence,conversation_id}' = :conversation_id
                      AND model_name = :model_name
                      AND phase IN ('dispatchable', 'unknown', 'settled')
                    """
                ),
                {"conversation_id": conversation_id, "model_name": model_name},
            )
