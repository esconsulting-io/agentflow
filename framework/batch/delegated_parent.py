"""Deliver a nested background child's notices to the manager invocation that delegated it.

A manager is a background sub-agent job that dispatched background children of
its own. While the manager's job is queued or processing, its turn loop reads
these injected parts (``framework.agents.manager_wait``). Any other source keeps
its root delivery: root children, children of a blocking sub-agent, and notices
whose manager already finished.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

import sqlalchemy as sa

from framework.batch.background_follow_up import owned_background_source
from framework.batch.job_store import sub_agent_async_job_id
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.database.migration_models import BatchJob, ConversationPart
from framework.services.conversation_service import ConversationService
from framework.streaming.conversation_stream_notifications import notify_conversation_stream_changed
from framework.utils.datetime_utils import utc_now_aware, utc_now_naive
from framework.utils.validation import require_non_empty_str

MANAGER_NOTICE_KINDS = frozenset({"background_completion", "child_agent_message"})


class ManagerDelivery(Enum):
    DELIVERED = "delivered"
    # A root child, or a notice whose root receipt already exists.
    ROOT_OWNED = "root_owned"
    MANAGER_FINISHED = "manager_finished"


def _live_manager_job(*, manager_call_id: str, conversation_id: str, tenant_id: str, user_id: str) -> sa.Select:
    """The delegating manager's job while it still accepts input, locked against its terminal transition."""
    config = BatchJob.job_metadata["config"]
    return (
        sa.select(BatchJob.id)
        .where(
            BatchJob.id == sub_agent_async_job_id(conversation_id, manager_call_id),
            BatchJob.created_by_user_id == user_id,
            BatchJob.status.in_(("queued", "processing")),
            BatchJob.job_metadata["operation"].astext == "sub_agent_async",
            BatchJob.job_metadata["tenant_id"].astext == tenant_id,
            config["conversation_id"].astext == conversation_id,
            config["tool_call_id"].astext == manager_call_id,
        )
        .with_for_update(read=True)
    )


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
    completion_review: dict[str, str] | None = None,
) -> ManagerDelivery:
    """Write one notice into its live manager's scope; any other outcome leaves the notice to the root.

    Idempotent by ``part_id``: a retry finds the delivered part even after the
    manager finished, and a root receipt saved earlier keeps the notice with the
    root. The manager's job row is held ``FOR SHARE`` while
    the part is inserted, so a manager that is finishing orders its terminal
    transition after a committed notice. A Stopped root raises
    ``OperationCancelled`` exactly as its root delivery would.
    """
    from framework.batch.subtree_cancellation import require_background_source_not_stopped

    if message_kind not in MANAGER_NOTICE_KINDS:
        raise ValueError(f"Unsupported manager notice kind: {message_kind!r}")
    require_non_empty_str(content, "content")
    db = await get_database()
    async with db.async_session_factory() as session:
        source = (
            await session.execute(owned_background_source(source_job_id=source_job_id, user_id=user_id))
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
    manager_call_id = require_non_empty_str(config.get("parent_call_id"), "parent_call_id")
    root_call_id = config.get("root_call_id")
    if manager_call_id == root_call_id:
        return ManagerDelivery.ROOT_OWNED

    seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
    async with db.async_session_factory() as session, session.begin():
        await require_background_source_not_stopped(
            session, conversation_id=conversation_id, root_call_id=root_call_id, user_id=user_id
        )
        existing = (
            await session.execute(
                sa.select(ConversationPart.parent_call_id, ConversationPart.content).where(
                    ConversationPart.id == part_id, ConversationPart.conversation_id == conversation_id
                )
            )
        ).one_or_none()
        if existing is not None:
            if existing.parent_call_id is None:
                return ManagerDelivery.ROOT_OWNED
            if existing.parent_call_id != manager_call_id or existing.content != content:
                raise ValueError("Manager notice conflicts with its durable identity")
            return ManagerDelivery.DELIVERED
        manager_job_id = await session.scalar(
            _live_manager_job(
                manager_call_id=manager_call_id, conversation_id=conversation_id, tenant_id=tenant_id, user_id=user_id
            )
        )
        if manager_job_id is None:
            return ManagerDelivery.MANAGER_FINISHED
        manager_mode = await session.scalar(
            sa.select(BatchJob.job_metadata["config"]["completion_mode"].astext).where(BatchJob.id == manager_job_id)
        )
        extra_metadata: dict[str, Any] = {
            "injected": True,
            "ui_hidden": True,
            "message_kind": message_kind,
            "task_id": source_job_id,
            **({"completion_review": completion_review} if completion_review is not None else {}),
        }
        notice_part = ConversationPartData(
            id=part_id,
            conversation_id=conversation_id,
            part_type="user",
            seq=seq,
            content=(
                f"{content}\n\nCompletion proposal {completion_review['proposal_part_id']} requires your "
                "typed accept or revise decision."
                if completion_review is not None
                else content
            ),
            parent_call_id=manager_call_id,
            root_call_id=root_call_id,
            extra_metadata=extra_metadata,
            started_at=utc_now_naive(),
        )
        if manager_mode == "parent_review":
            if completion_review is not None:
                source_state = await session.scalar(
                    sa.select(BatchJob.job_metadata).where(BatchJob.id == source_job_id).with_for_update(read=True)
                )
                review_state = source_state.get("completion_review") if isinstance(source_state, dict) else None
                if (
                    set(completion_review) != {"proposal_part_id"}
                    or not isinstance(review_state, dict)
                    or review_state.get("phase") != "awaiting_review"
                    or review_state.get("proposal_part_id") != completion_review["proposal_part_id"]
                ):
                    raise PermissionError("Completion proposal no longer matches its owned review task")
            from framework.batch.completion_review import record_child_review_input_in_session

            await record_child_review_input_in_session(
                session,
                manager_job_id,
                child_job_id=source_job_id,
                part=notice_part,
                now=utc_now_aware(),
            )
        else:
            await db.create_conversation_part(notice_part, session=session)
    await notify_conversation_stream_changed(conversation_id)
    return ManagerDelivery.DELIVERED


__all__ = ["MANAGER_NOTICE_KINDS", "ManagerDelivery", "deliver_to_delegated_manager"]
