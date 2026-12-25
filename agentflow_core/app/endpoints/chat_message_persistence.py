"""Reserve message sequence numbers and persist chat input."""

import asyncio
from datetime import datetime
from typing import Any

from fastapi import HTTPException

from agentflow_core import conversation_part_store
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.shared import (
    ERROR_CODE_ALREADY_PROCESSED,
    ERROR_CODE_SEQ_RESERVATION_EXHAUSTED,
    conflict_error,
    logger,
)
from agentflow_core.context.turn_input import build_turn_input_artifact
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database._sqlstate import (
    PG_UNIQUE_VIOLATION,
    constraint_name,
    is_conversation_part_seq_collision,
    sqlstate,
)
from agentflow_core.database.base import (
    ATTACHMENT_REFERENCE_IDS_METADATA_KEY,
    AttachmentLinkingError,
    ConversationPartData,
)
from agentflow_core.database.errors import ConstraintViolation
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.reference import eval_environment_now
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.observability import runtime_events
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.prompts.runtime_blocks import (
    build_user_turn_input_with_runtime_context,
    extract_persisted_runtime_user_context_blocks,
    merge_prompt_block_groups,
)
from agentflow_core.utils.datetime_utils import as_utc_aware
from agentflow_core.utils.json_types import JsonObject

_CONVERSATION_PART_PKEY_CONSTRAINT = "conversation_parts_pkey"


_USER_MESSAGE_SEQ_COLLISION_MAX_ATTEMPTS = 3


class _UserMessageSeqCollision(Exception):
    """Raised when a user message insert loses the conversation seq race."""


def _is_user_message_duplicate_part(exc: ConstraintViolation) -> bool:
    return sqlstate(exc) == PG_UNIQUE_VIOLATION and constraint_name(exc) == _CONVERSATION_PART_PKEY_CONSTRAINT


async def _persist_user_message(
    *,
    conversation_id: str,
    message_id: str,
    content: str,
    seq: int,
    log_label: str,
    root_call_id: str | None = None,
    user_turn_metadata: dict[str, Any] | None = None,
    extra_metadata: dict[str, Any] | None = None,
    turn_input: dict[str, Any] | None = None,
    attachment_ids: list[str] | None = None,
    started_at: datetime,
) -> ConversationPartData:
    """Persist the raw user message and link attachments."""
    try:
        add_message_kwargs: dict[str, Any] = {
            "conversation_id": conversation_id,
            "content": content,
            "seq": seq,
            "part_id": message_id,
            "root_call_id": root_call_id,
            "started_at": started_at,
        }
        if user_turn_metadata is not None:
            add_message_kwargs["enrichment_data"] = user_turn_metadata
        if extra_metadata is not None:
            add_message_kwargs["extra_metadata"] = extra_metadata
        if turn_input is not None:
            add_message_kwargs["turn_input"] = turn_input
        if attachment_ids:
            add_message_kwargs["attachment_ids"] = attachment_ids
        return await ConversationService.add_user_message_part(**add_message_kwargs)
    except ConstraintViolation as e:
        db_sqlstate = sqlstate(e)
        db_constraint = constraint_name(e)
        if is_conversation_part_seq_collision(e):
            runtime_events.log_chat_user_message_seq_collision(
                logger, conversation_id, message_id, seq, db_constraint, db_sqlstate, exc_info=True
            )
            raise _UserMessageSeqCollision() from e

        if not _is_user_message_duplicate_part(e):
            runtime_events.log_chat_user_message_integrity_error(
                logger, log_label, conversation_id, message_id, seq, db_constraint, db_sqlstate, exc_info=True
            )
            raise

        logger.info(
            f"Duplicate user message part conversation_id={conversation_id} message_id={message_id} "
            f"constraint={db_constraint} sqlstate={db_sqlstate}; treating request as already processed"
        )
        raise conflict_error(
            error_code=ERROR_CODE_ALREADY_PROCESSED,
            message=(
                "Message has already been processed. Reconnect to "
                f"/api/v1/conversations/{conversation_id}/stream or fetch conversation history."
            ),
            extra={"conversation_id": conversation_id, "message_id": message_id},
        ) from e
    except AttachmentLinkingError as e:
        attachment_snapshots = user_turn_metadata.get("attachments") if isinstance(user_turn_metadata, dict) else None
        snapshot_ids = (
            [snapshot.get("file_id") for snapshot in attachment_snapshots if isinstance(snapshot, dict)]
            if isinstance(attachment_snapshots, list)
            else []
        )
        failed_ids = set(e.attachment_ids)
        already_linked_ids = set(e.already_linked_ids)
        requested_ids = set(attachment_ids or [])
        if (
            failed_ids
            and failed_ids == already_linked_ids
            and failed_ids.issubset(requested_ids)
            and failed_ids.issubset(snapshot_ids)
        ):
            reference_metadata = dict(extra_metadata or {})
            existing_reference_ids = reference_metadata.get(ATTACHMENT_REFERENCE_IDS_METADATA_KEY, [])
            if not isinstance(existing_reference_ids, list) or not all(
                isinstance(attachment_id, str) for attachment_id in existing_reference_ids
            ):
                raise ApiError(
                    400, ErrorCode.ATTACHMENT_REFERENCE_INVALID, "Invalid attachment reference metadata"
                ) from None
            reference_id_set = {*existing_reference_ids, *already_linked_ids}
            reference_metadata[ATTACHMENT_REFERENCE_IDS_METADATA_KEY] = [
                attachment_id for attachment_id in snapshot_ids if attachment_id in reference_id_set
            ]
            remaining_attachment_ids = [
                attachment_id for attachment_id in attachment_ids or [] if attachment_id not in already_linked_ids
            ]
            logger.info(
                f"Persisting previously linked attachments as user message references "
                f"conversation_id={conversation_id} message_id={message_id} "
                f"reference_attachment_ids={list(e.already_linked_ids)} "
                f"link_attachment_ids={remaining_attachment_ids}"
            )
            return await _persist_user_message(
                conversation_id=conversation_id,
                message_id=message_id,
                content=content,
                seq=seq,
                log_label=log_label,
                root_call_id=root_call_id,
                user_turn_metadata=user_turn_metadata,
                extra_metadata=reference_metadata,
                turn_input=turn_input,
                attachment_ids=remaining_attachment_ids or None,
                started_at=started_at,
            )

        runtime_events.log_chat_attachment_link_failed(logger, conversation_id, message_id, list(e.attachment_ids))
        raise ApiError(400, ErrorCode.ATTACHMENT_LINK_FAILED, str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        e.add_note(
            f"Failed to persist {log_label} user message conversation_id={conversation_id} message_id={message_id}"
        )
        raise


async def reserve_seq_and_persist_user_message(
    *,
    conversation_id: str | None,
    message_id: str | None,
    content: str,
    log_label: str,
    root_call_id: str | None = None,
    user_turn_metadata: JsonObject | None = None,
    extra_metadata: JsonObject | None = None,
    turn_input: JsonObject | None = None,
    attachment_ids: list[str] | None = None,
    reserved_seq_task: asyncio.Task[int] | None = None,
    eval_environment: str | None = None,
    accepted_started_at: datetime | None = None,
) -> tuple[int, datetime | None]:
    """Reserve sequence range and persist the user message + link attachments.

    Both the seq reservation and the DB write are awaited to guarantee the
    message is persisted before the agent starts processing.

    Under an eval environment the row is stamped with the environment's frozen
    reference moment instead of the wall clock. The agent's clock is not
    supposed to move during an environment run, and freezing it here -- at the one
    place the value is written -- is what makes the live turn and every later
    rebuild of it render the identical ``<sent_at/>`` anchor. Freezing it at
    read time instead would give the live turn the frozen moment and the
    rebuilt turn the stored wall clock, which is a guaranteed prefix break on
    the very next request.
    """
    started_at = (
        accepted_started_at if accepted_started_at is not None else as_utc_aware(eval_environment_now(eval_environment))
    )
    if reserved_seq_task is not None:
        initial_seq = await reserved_seq_task
    else:
        initial_seq = (
            await conversation_part_store.reserve_conversation_part_seq_block(conversation_id) if conversation_id else 0
        )

    if conversation_id and message_id:
        seq_to_persist = initial_seq
        for attempt in range(1, _USER_MESSAGE_SEQ_COLLISION_MAX_ATTEMPTS + 1):
            try:
                persisted_part = await _persist_user_message(
                    conversation_id=conversation_id,
                    message_id=message_id,
                    content=content,
                    seq=seq_to_persist,
                    log_label=log_label,
                    root_call_id=root_call_id,
                    user_turn_metadata=user_turn_metadata,
                    extra_metadata=extra_metadata,
                    turn_input=turn_input,
                    attachment_ids=attachment_ids,
                    started_at=started_at,
                )
                initial_seq = seq_to_persist + 1
                persisted_started_at = getattr(persisted_part, "started_at", None)
                break
            except _UserMessageSeqCollision as exc:
                if attempt >= _USER_MESSAGE_SEQ_COLLISION_MAX_ATTEMPTS:
                    safe_increment(
                        "conversation.user_message_seq_collision.exhausted",
                        tags=[
                            f"attempts:{attempt}",
                            f"error_code:{ERROR_CODE_SEQ_RESERVATION_EXHAUSTED}",
                        ],
                    )
                    runtime_events.log_chat_user_message_seq_retries_exhausted(
                        logger,
                        conversation_id,
                        message_id,
                        attempt,
                        seq_to_persist,
                        ERROR_CODE_SEQ_RESERVATION_EXHAUSTED,
                        exc_info=True,
                    )
                    raise ApiError(
                        503,
                        ErrorCode.CONVERSATION_SEQ_RESERVATION_EXHAUSTED,
                        f"{ERROR_CODE_SEQ_RESERVATION_EXHAUSTED}: "
                        "Could not reserve a conversation message sequence after multiple attempts. "
                        "Retry the request.",
                    ) from exc

                recovered_seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id)
                runtime_events.log_chat_user_message_seq_recovered(
                    logger, conversation_id, message_id, attempt, seq_to_persist, recovered_seq
                )
                seq_to_persist = recovered_seq
    else:
        persisted_started_at = None

    return initial_seq, persisted_started_at


def _build_persisted_turn_input(
    content: Any,
    *,
    request_context: RuntimeContext,
    runtime_prompt_groups: Any,
    registered_prompt_groups: Any | None = None,
) -> dict[str, Any]:
    """Build hidden replay input for context that is safe to preserve.

    The user-facing transcript remains the raw user message. Replay-safe
    runtime context, such as page and selection, is persisted so future history
    rebuilds can show the model the same user-turn context. Controller-owned
    state, such as active goals, stays out of replay and is reloaded fresh.
    """
    merged_prompt_groups = (
        merge_prompt_block_groups(runtime_prompt_groups, registered_prompt_groups)
        if registered_prompt_groups is not None
        else runtime_prompt_groups
    )
    prefixes = list(merged_prompt_groups.sorted_user_prefixes())
    replay_content = build_user_turn_input_with_runtime_context(
        content,
        prefixes=prefixes,
        context_blocks=extract_persisted_runtime_user_context_blocks(request_context),
    )
    return build_turn_input_artifact(replay_content)
