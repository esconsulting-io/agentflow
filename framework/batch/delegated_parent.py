"""Deliver nested child notices through the recipient's ordinary conversation admission."""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

import sqlalchemy as sa

from framework.batch.background_follow_up import owned_background_source
from framework.batch.job_store import sub_agent_async_job_id
from framework.cancellation import OperationCancelled
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.database.migration_models import ConversationPart
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.execution.runtime_partition import bound_scope_partition
from framework.services.agent_message_service import send_task_message
from framework.services.conversation_service import ConversationService
from framework.services.sub_agent_messaging_service import (
    TASK_NOT_RUNNING,
    RuntimeScope,
    delegated_conversation_is_stopped,
)
from framework.tools.runtime_context import build_tool_runtime_context
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.db_session import session_scope
from framework.utils.validation import require_non_empty_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

MANAGER_NOTICE_KINDS = frozenset({"background_completion", "child_agent_message"})


class ManagerDelivery(Enum):
    DELIVERED = "delivered"
    # A root child, or a notice whose root receipt already exists.
    ROOT_OWNED = "root_owned"
    MANAGER_FINISHED = "manager_finished"


async def deliver_to_delegated_manager(
    *,
    source_job_id: str,
    source_call_id: str,
    conversation_id: str,
    part_id: str,
    content: str,
    message_kind: str,
    tenant_id: str,
    user_id: str,
    session: AsyncSession | None = None,
) -> ManagerDelivery:
    """Keep notice identity and route active and idle recipients through ordinary message scheduling.

    ``session`` serves the source, stop and manager reads; message delivery runs in its own transactions.
    """

    if message_kind not in MANAGER_NOTICE_KINDS:
        raise ValueError(f"Unsupported manager notice kind: {message_kind!r}")
    require_non_empty_str(content, "content")
    db = await get_database()
    async with session_scope(db, session) as read_session:
        source = (
            await read_session.execute(owned_background_source(source_job_id=source_job_id, user_id=user_id))
        ).one_or_none()
    if source is None:
        raise PermissionError("Background notice source is no longer owned in an editable conversation")
    config = source.metadata["config"]
    if (
        source.metadata.get("tenant_id") != tenant_id
        or config.get("conversation_id") != conversation_id
        or config.get("tool_call_id") != source_call_id
    ):
        raise PermissionError("Background notice does not match its source job")
    async with session_scope(db, session) as read_session:
        if await delegated_conversation_is_stopped(
            read_session,
            config.get("delegation_task_id", source_job_id),
            RuntimeScope(
                user_id=user_id, tenant_id=tenant_id, agent_id=config["agent_id"], conversation_id=conversation_id
            ),
        ):
            raise OperationCancelled(source_call_id)
    manager_call_id = require_non_empty_str(config.get("parent_call_id"), "parent_call_id")
    root_call_id = config.get("root_call_id")
    if manager_call_id == root_call_id:
        return ManagerDelivery.ROOT_OWNED

    async with session_scope(db, session) as read_session:
        existing = (
            await read_session.execute(
                sa.select(ConversationPart.parent_call_id, ConversationPart.content).where(
                    ConversationPart.id == part_id, ConversationPart.conversation_id == conversation_id
                )
            )
        ).one_or_none()
        if existing is not None:
            if existing.content != content:
                raise ValueError("Manager notice conflicts with its durable identity")
            if existing.parent_call_id is None:
                return ManagerDelivery.ROOT_OWNED
        manager_id = sub_agent_async_job_id(conversation_id, manager_call_id)
        manager = (
            await read_session.execute(owned_background_source(source_job_id=manager_id, user_id=user_id))
        ).one_or_none()
    if manager is None:
        return ManagerDelivery.MANAGER_FINISHED
    manager_config = manager.metadata["config"]
    request_context = RuntimeContext.from_payload(manager_config["request_context"])
    request_context.background_task_id = (
        sub_agent_async_job_id(conversation_id, manager_config["parent_call_id"])
        if manager_config["parent_call_id"] != manager_config["root_call_id"]
        else None
    )
    runtime = build_tool_runtime_context(
        call_id=part_id,
        parent_call_id=manager_config["parent_call_id"],
        root_call_id=manager_config["root_call_id"],
        conversation_id=conversation_id,
        user_id=user_id,
        tenant_id=tenant_id,
        agent_id=manager_config["agent_id"],
        request_context=request_context,
    )
    seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
    part = ConversationPartData(
        id=part_id,
        conversation_id=conversation_id,
        part_type="user",
        seq=seq,
        content=content,
        parent_call_id=manager_call_id,
        root_call_id=root_call_id,
        extra_metadata={"injected": True, "ui_hidden": True, "message_kind": message_kind, "task_id": source_job_id},
        started_at=utc_now_naive(),
    )
    try:
        with bound_scope_partition(source.scope_partition_key):
            await send_task_message(
                task_id=manager_id, message=content, runtime=runtime, tool_name="message_agent", input_part=part
            )
    except ToolError as exc:
        if exc.error_type != TASK_NOT_RUNNING:
            raise
        raise OperationCancelled(manager_call_id) from exc
    return ManagerDelivery.DELIVERED


__all__ = ["MANAGER_NOTICE_KINDS", "ManagerDelivery", "deliver_to_delegated_manager"]
