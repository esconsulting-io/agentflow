"""Durable background-job helpers for manual conversation compression."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import re
from typing import Any, NotRequired, TypedDict

from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.batch.job_store import (
    ASYNC_JOB_TERMINAL_STATUSES,
    SELF_MANAGED_JOB_MARKER,
    BatchJobAlreadyExists,
    BatchJobDeletionConflict,
    create_claimed_job,
    delete_job,
    find_job_by_idempotency_key,
    mark_completed as mark_batch_job_completed,
    mark_failed as mark_batch_job_failed,
    save_results as save_batch_job_results,
)
from agentflow_core.database.job_control.job_claim import BatchJobOwnership
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.utils.json_types import JsonObject

MANUAL_COMPRESSION_JOB_OPERATION = "conversation_compression"
MANUAL_COMPRESSION_JOB_PREFIX = "manual_conversation_compression"

_CONVERSATION_SUMMARY_RE = re.compile(r"<conversation_summary>\s*(.*?)\s*</conversation_summary>", re.DOTALL)


def _conversation_summary_text_from_message(message: dict[str, Any] | None) -> str | None:
    if not message:
        return None
    content = message.get("content")
    if not isinstance(content, str):
        return None
    match = _CONVERSATION_SUMMARY_RE.search(content)
    if match:
        return match.group(1).strip()
    return content.strip() or None


class ConversationCompressionResult(TypedDict):
    """Outcome of one manual compression, streamed to the caller and saved as the job result."""

    conversation_id: str
    status: str
    original_message_count: int
    compressed_message_count: int | None
    summary_created: bool
    summary_text: str | None
    messages_dropped: int | None
    checkpoint_persisted: bool
    checkpoint_covered_until_seq: int | None
    checkpoint_updated_at: object
    message: NotRequired[str]
    background_job_id: NotRequired[str]
    background_job: NotRequired[dict[str, str]]


def conversation_compression_result(
    *,
    conversation_id: str,
    original_message_count: int,
    pruned: list[JsonObject],
    checkpoint: JsonObject | None,
    prior_covered_until_seq: int | None = None,
) -> ConversationCompressionResult:
    summary_msg = next(
        (m for m in pruned if isinstance(m.get("content"), str) and "<conversation_summary>" in m["content"]),
        None,
    )
    messages_dropped = original_message_count - len(pruned)
    summary_created = summary_msg is not None
    summary_text = _conversation_summary_text_from_message(summary_msg)
    # Judge persistence on durable checkpoint coverage, not summary-text
    # equality. A concurrent background refresh that advances ``summary_text``
    # (and ``covered_until_seq``) between the prune and the checkpoint re-read
    # used to make a perfectly valid compaction report ``failed``. Checkpoint
    # coverage is monotonic under CAS, so any checkpoint whose
    # ``covered_until_seq`` is at least the pre-compaction coverage proves a
    # durable summary covers the compacted body — regardless of which writer
    # (this compaction or a racing refresh) won the write.
    #
    # The comparison is ``>=``, not ``>``: success means "a durable summary
    # covers the body", NOT "this call won the CAS". Equality is the idempotent
    # manual re-click — the checkpoint already covered the body, so
    # ``compact_history`` reused it and re-prepended its summary
    # without advancing coverage. That is a success; ``>`` would falsely fail it.
    checkpoint_covered_until_seq = checkpoint.get("covered_until_seq") if isinstance(checkpoint, dict) else None
    coverage_present = isinstance(checkpoint_covered_until_seq, int) and (
        prior_covered_until_seq is None or checkpoint_covered_until_seq >= prior_covered_until_seq
    )
    checkpoint_persisted = isinstance(checkpoint, dict) and (not summary_created or coverage_present)
    message = None
    if summary_created and checkpoint_persisted:
        status = "summarized"
    elif summary_created:
        status = "failed"
        message = "Chat history summary was generated but could not be saved"
    elif messages_dropped > 0:
        status = "failed"
        message = "Chat history summarization failed"
    else:
        status = "not_needed"

    result: ConversationCompressionResult = {
        "conversation_id": conversation_id,
        "status": status,
        "original_message_count": original_message_count,
        "compressed_message_count": len(pruned),
        "summary_created": summary_created,
        "summary_text": summary_text,
        "messages_dropped": messages_dropped,
        "checkpoint_persisted": checkpoint_persisted,
        "checkpoint_covered_until_seq": checkpoint_covered_until_seq,
        "checkpoint_updated_at": checkpoint.get("updated_at") if isinstance(checkpoint, dict) else None,
    }
    if message:
        result["message"] = message
    return result


def manual_compression_idempotency_key(conversation_id: str) -> str:
    return f"{MANUAL_COMPRESSION_JOB_OPERATION}:{conversation_id}"


def manual_compression_job_id(*, tenant_id: str, user_id: str, conversation_id: str) -> str:
    safe_conversation_id = re.sub(r"[^A-Za-z0-9_.:-]+", "_", conversation_id).strip("_") or "conversation"
    digest = hashlib.sha256(f"{tenant_id}:{user_id}:{conversation_id}".encode()).hexdigest()[:24]
    prefix = f"{MANUAL_COMPRESSION_JOB_PREFIX}:"
    suffix = f":{digest}"
    max_safe_length = max(1, 255 - len(prefix) - len(suffix))
    return f"{prefix}{safe_conversation_id[:max_safe_length]}{suffix}"


def manual_compression_job_payload(job_id: str) -> dict[str, str]:
    return {
        "id": job_id,
        "status_url": f"/api/v1/batches/{job_id}",
        "stream_url": f"/api/v1/batches/{job_id}/stream",
    }


def _manual_compression_running_detail(job_id: str) -> dict[str, Any]:
    return {
        "message": "Chat history summarization is already running for this conversation",
        "background_job_id": job_id,
        "background_job": manual_compression_job_payload(job_id),
    }


def _manual_compression_running_error(job_id: str, *, message: str | None = None) -> ApiError:
    detail = _manual_compression_running_detail(job_id)
    if message is not None:
        detail["message"] = message
    return ApiError(409, ErrorCode.COMPRESSION_IN_PROGRESS, legacy_detail_message(detail), detail, legacy_detail=detail)


async def prepare_manual_compression_job(
    *,
    job_id: str,
    tenant_id: str,
    user_id: str,
    conversation_id: str,
    agent_id: str,
) -> BatchJobOwnership:
    idempotency_key = manual_compression_idempotency_key(conversation_id)
    metadata = JobMetadata(
        operation=MANUAL_COMPRESSION_JOB_OPERATION,
        idempotency_key=idempotency_key,
        config={
            "conversation_id": conversation_id,
            "agent_id": agent_id,
            "title": "Summarizing chat history",
            "description": "Compressing older messages while preserving recent context",
            "managed_by": SELF_MANAGED_JOB_MARKER,
        },
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )

    job_items = [{"conversation_id": conversation_id, "agent_id": agent_id}]

    async def _create_and_claim_job() -> BatchJobOwnership:
        return await create_claimed_job(
            job_id,
            user_id,
            job_items,
            metadata,
        )

    try:
        return await _create_and_claim_job()
    except BatchJobAlreadyExists as exc:
        existing = await find_job_by_idempotency_key(
            user_id=user_id,
            idempotency_key=idempotency_key,
        )
        if not existing:
            raise

        existing_job_id = str(existing.get("id") or job_id)
        existing_status = str(existing.get("status") or "")
        if existing_status in ASYNC_JOB_TERMINAL_STATUSES:
            try:
                await delete_job(existing_job_id)
            except BatchJobDeletionConflict as deletion_exc:
                raise _manual_compression_running_error(
                    existing_job_id,
                    message=f"The previous summarization job cannot yet be replaced: {deletion_exc}",
                ) from deletion_exc
            try:
                return await _create_and_claim_job()
            except BatchJobAlreadyExists as retry_exc:
                retry_existing = await find_job_by_idempotency_key(
                    user_id=user_id,
                    idempotency_key=idempotency_key,
                )
                retry_existing_job_id = str(retry_existing.get("id") or job_id) if retry_existing else job_id
                raise _manual_compression_running_error(retry_existing_job_id) from retry_exc
        raise _manual_compression_running_error(existing_job_id) from exc


async def finish_manual_compression_job(ownership: BatchJobOwnership, result: ConversationCompressionResult) -> None:
    status = str(result.get("status") or "")
    success = status not in {"failed"}
    await save_batch_job_results(
        ownership,
        [
            {
                "index": 0,
                "success": success,
                "result": result if success else None,
                "error": None if success else result.get("message") or "Chat history summarization failed",
            }
        ],
    )
    if success:
        await mark_batch_job_completed(ownership)
    else:
        await mark_batch_job_failed(ownership, result.get("message") or "Chat history summarization failed")


async def fail_manual_compression_job(ownership: BatchJobOwnership, exc: BaseException) -> None:
    message = str(exc) or type(exc).__name__
    await save_batch_job_results(
        ownership,
        [
            {
                "index": 0,
                "success": False,
                "result": None,
                "error": message,
            }
        ],
    )
    await mark_batch_job_failed(ownership, message)


async def fail_manual_compression_job_best_effort(ownership: BatchJobOwnership, exc: BaseException) -> None:
    with contextlib.suppress(Exception, asyncio.CancelledError):
        await fail_manual_compression_job(ownership, exc)
