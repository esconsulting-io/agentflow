"""Commit the user's compare selection before dispatching stops for discarded responses."""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy import text

from agentflow_core.batch import subtree_cancellation
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.conversations.access_control_service import require_conversation_access
from agentflow_core.database import response_write_fences
from agentflow_core.database.base import COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR, compare_variant_group
from agentflow_core.database.connection import get_database, resolved_tenant_name
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.response_write_fences import SelectedResponseWriter
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import write_scope

logger = get_logger()


async def select_conversation_compare_variant(
    conversation_id: str, kept_root_call_id: str, *, selector_user_id: str
) -> tuple[list[str], list[tuple[str, str | None]], SelectedResponseWriter | None]:

    store = ConversationPartStore(await get_database())
    tenant_id = cast(str, resolved_tenant_name())
    pending_stops: list[tuple[str, dict[str, Any]]] = []
    async with write_scope(store.db, None) as scoped:
        writer = await response_write_fences.select_response_writer_in_session(
            scoped, conversation_id, kept_root_call_id
        )
        roots = (
            list(writer.response_root_call_ids)
            if writer is not None
            else await store.list_conversation_root_call_ids_with_prefix(
                conversation_id=conversation_id,
                base_root_call_id=cast(str, compare_variant_group(kept_root_call_id)),
                variant_separator=COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR,
                session=scoped,
            )
        )
        await scoped.execute(text("SELECT id FROM conversations WHERE id=:id FOR UPDATE"), {"id": conversation_id})
        await require_conversation_access(
            conversation_id, selector_user_id, required_access_level="editor", session=scoped
        )
        if kept_root_call_id not in roots:
            raise ValueError("Selected compare response does not exist in this conversation")
        if writer is not None and writer.cancellation_handles:
            pending_stops = await subtree_cancellation.enqueue_response_stops_in_session(
                scoped,
                selected=writer,
                conversation_id=conversation_id,
                selector_user_id=selector_user_id,
                tenant_id=tenant_id,
                scope_partition_key=current_runtime_scope_partition(),
            )
        discarded = [root for root in roots if root != kept_root_call_id]
        replaced = await store._replace_response_roots_in_session(scoped, conversation_id, discarded)
    for job_id, request_payload in pending_stops:
        assert writer is not None
        try:
            subtree_cancellation.schedule_subtree_cancellation(
                job_id, request_payload, tenant_id=tenant_id, user_id=writer.actor_id
            )
        except Exception as exc:  # noqa: BLE001 — the committed queued job retains delivery ownership
            logger.warning(
                "Response Stop wake was not confirmed; its durable job is retained",
                event="compare_selection.stop_wake_unavailable",
                data={"conversation_id": conversation_id, "job_id": job_id, "error_type": type(exc).__name__},
                exc_info=True,
            )
    if replaced:
        await notify_conversation_stream_changed(conversation_id)
    return roots, replaced, writer
