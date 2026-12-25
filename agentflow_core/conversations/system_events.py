"""Canonical durable conversation system-event contract.

The registry owns event names, model-history visibility, timeline visibility,
wire metadata, and the internal actions each event may expose. Producers call
``write_system_event`` rather than rebuilding the ``<system_events>`` envelope
or its reserved metadata independently.

``SystemEventStore.add_system_event_part`` remains the low-level storage
primitive because Agent Lab intentionally uses ``part_type='system_event'`` as
prompt storage rather than as a customer-facing timeline event.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import IntegrityError

from agentflow_core import conversation_part_store
from agentflow_core.database import conversation_part_queries
from agentflow_core.database._sqlstate import is_conversation_part_seq_collision
from agentflow_core.database.base import SYSTEM_EVENT_PART_TYPE, ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.models.system_events import (
    BuiltSystemEvent,
    SystemEventInternalAction,
    SystemEventKind,
    build_system_event,
)
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.json_types import JsonObject, json_object_arg

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class SystemEventStore:
    """Persist system parts under the caller's transaction or a standalone write."""

    @staticmethod
    async def add_system_event_part(
        conversation_id: str,
        content: str,
        part_id: str,
        extra_metadata: JsonObject | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        *,
        session: AsyncSession | None = None,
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

        A supplied session owns commit and the subsequent stream notification.
        Integrity errors propagate to its owner without retrying inside an aborted transaction.
        """
        if not isinstance(part_id, str) or not part_id.strip():
            raise ValueError("part_id is required for system event parts")
        session_kwargs: dict[str, Any] = {"session": session} if session is not None else {}
        db = await get_database()
        metadata = json_object_arg(extra_metadata, "extra_metadata")
        existing = await conversation_part_store.ConversationPartStore(db).update_conversation_part(
            part_id,
            {
                "content": content,
                "extra_metadata": metadata,
                "completed_at": utc_now_aware(),
            },
            bump_conversation_activity=True,
            **session_kwargs,
        )
        if existing:
            return existing
        seq = await conversation_part_store.reserve_conversation_part_seq_block(
            conversation_id, block_size=1, **session_kwargs
        )
        try:
            return await conversation_part_store.ConversationPartStore(db).create_conversation_part(
                SystemEventStore._system_event_part_data(
                    conversation_id=conversation_id,
                    content=content,
                    part_id=part_id,
                    extra_metadata=metadata,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    seq=seq,
                ),
                **session_kwargs,
            )
        except IntegrityError as exc:
            if session is not None:
                raise  # The caller owns rollback; never retry inside an aborted transaction.
            replayed = await conversation_part_store.ConversationPartStore(db).update_conversation_part(
                part_id,
                {
                    "content": content,
                    "extra_metadata": metadata,
                    "completed_at": utc_now_aware(),
                },
                bump_conversation_activity=True,
            )
            if replayed is not None:
                return replayed
            if is_conversation_part_seq_collision(exc) and hasattr(db, "repair_conversation_part_seq_counter"):
                await conversation_part_store.ConversationPartStore(db).repair_conversation_part_seq_counter(
                    conversation_id
                )
                retry_seq = await conversation_part_store.reserve_conversation_part_seq_block(
                    conversation_id,
                    block_size=1,
                )
                return await conversation_part_store.ConversationPartStore(db).create_conversation_part(
                    SystemEventStore._system_event_part_data(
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
            started_at=utc_now_aware(),
        )


async def write_system_event(
    *,
    conversation_id: str,
    part_id: str,
    kind: SystemEventKind,
    trigger_display: str,
    body: str,
    attrs: Mapping[str, object | None] | None = None,
    metadata: Mapping[str, object] | None = None,
    internal_action: SystemEventInternalAction | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
) -> ConversationPartData:
    """Persist one registered durable conversation event."""
    event = build_system_event(
        kind=kind,
        trigger_display=trigger_display,
        body=body,
        attrs=attrs,
        metadata=metadata,
        internal_action=internal_action,
    )
    return await persist_built_system_event(
        conversation_id=conversation_id,
        part_id=part_id,
        event=event,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
    )


async def write_system_event_in_session(
    session: AsyncSession,
    *,
    conversation_id: str,
    part_id: str,
    kind: SystemEventKind,
    trigger_display: str,
    body: str,
    attrs: Mapping[str, object | None] | None = None,
    metadata: Mapping[str, object] | None = None,
    internal_action: SystemEventInternalAction | None = None,
) -> None:
    """Persist a canonical top-level event in the caller's database transaction."""
    event = build_system_event(
        kind=kind,
        trigger_display=trigger_display,
        body=body,
        attrs=attrs,
        metadata=metadata,
        internal_action=internal_action,
    )
    await conversation_part_queries.upsert_system_event_parts(
        session,
        conversation_id=conversation_id,
        system_events=[{"part_id": part_id, "content": event.content, "extra_metadata": event.extra_metadata}],
    )


async def persist_built_system_event(
    *,
    conversation_id: str,
    part_id: str,
    event: BuiltSystemEvent,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
) -> ConversationPartData:
    """Persist an event already built for a shared transactional payload path."""

    return await SystemEventStore.add_system_event_part(
        conversation_id=conversation_id,
        content=event.content,
        part_id=part_id,
        extra_metadata=event.extra_metadata,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
    )


__all__ = ["write_system_event", "write_system_event_in_session", "persist_built_system_event"]
