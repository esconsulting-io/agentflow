"""Canonical durable conversation system-event contract.

The registry owns event names, model-history visibility, timeline visibility,
wire metadata, and the internal actions each event may expose. Producers call
``write_system_event`` rather than rebuilding the ``<system_events>`` envelope
or its reserved metadata independently.

``ConversationService.add_system_event_part`` remains the low-level storage
primitive because Agent Lab intentionally uses ``part_type='system_event'`` as
prompt storage rather than as a customer-facing timeline event.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from framework.database.base import ConversationPartData
from framework.models.system_events import (
    BuiltSystemEvent,
    SystemEventInternalAction,
    SystemEventKind,
    build_system_event,
)
from framework.services.conversation_service import ConversationService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from framework.database.postgresql import PostgreSQLDatabase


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
    database: PostgreSQLDatabase,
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
    await database._upsert_system_event_parts(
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

    return await ConversationService.add_system_event_part(
        conversation_id=conversation_id,
        content=event.content,
        part_id=part_id,
        extra_metadata=event.extra_metadata,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
    )


__all__ = ["write_system_event", "write_system_event_in_session", "persist_built_system_event"]
