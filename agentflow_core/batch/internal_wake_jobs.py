"""One lifecycle for durable internal jobs that wake a root agent.

Background completion, child-message, goal and artifact/question
follow-ups share claim, cancellation, heartbeat, bounded execution and terminal
classification. Deferral never consumes retry attempts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from agentflow_core.batch import async_job_payloads
from agentflow_core.batch.async_job_payloads import BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS
from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_store import (
    RetryProcessingOutcome,
    defer_processing_job,
    mark_completed,
    mark_failed,
    mark_processing,
    retry_processing_job,
    run_with_processing_lease,
    save_results,
)
from agentflow_core.cancellation import OperationCancelled, await_with_cancellation, deregister_call
from agentflow_core.context.call_registration import register_call
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost, BatchJobOwnership, job_claim_scope
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.root_turn_authority import detached_root_turn
from agentflow_core.execution_contract import TERMINAL_OUTCOME_INCOMPLETE, execution_status_for_terminal_outcome
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()

INTERNAL_WAKE_JOB_MAX_ATTEMPTS = 3
INTERNAL_WAKE_RETRY_BACKOFF_SECONDS = 30
INTERNAL_WAKE_DEFER_SECONDS = 2.0


def _result(success: bool, result: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"index": 0, "success": success, "result": result, "error": None if success else str(result)}]


async def _defer(ownership: BatchJobOwnership, reason: str, *, role: str, delay_seconds: float) -> None:
    logger.info(
        "Internal wake job deferred",
        event="internal_wake_job.deferred",
        data={"job_id": ownership.job_id, "role": role, "reason": reason},
    )
    await defer_processing_job(ownership, reason, delay_seconds=delay_seconds)


async def run_internal_wake_job(
    *,
    job_id: str,
    tenant_id: str,
    user_id: str,
    role: str,
    work: Callable[[BatchJobOwnership], Awaitable[str | dict[str, Any]]],
    defer_seconds: float = INTERNAL_WAKE_DEFER_SECONDS,
    max_attempts: int = INTERNAL_WAKE_JOB_MAX_ATTEMPTS,
) -> None:
    """Run work under a cancellable, bounded claim and persist its status or structured receipt."""
    if type(max_attempts) is not int or max_attempts <= 0:
        raise ValueError("max_attempts must be a positive integer")
    if defer_seconds <= 0:
        raise ValueError("defer_seconds must be positive")
    ownership = await mark_processing(job_id)
    if ownership is None:
        logger.info("Skipping internal wake job because it is not queued", data={"job_id": job_id, "role": role})
        return
    call_id = f"batch_{job_id}"
    try:
        cancellation_token = await register_call(call_id, tenant=tenant_id, user_id=user_id, require_distributed=True)
    except Exception as exc:  # noqa: BLE001 - registration is transient infrastructure; the job stays durable
        logger.warning(
            "Cancellation registration failed", event="batch.wake.cancellation_register_failed", exc_info=True
        )
        await _defer(
            ownership,
            f"Cancellation registration failed: {type(exc).__name__}",
            role=role,
            delay_seconds=defer_seconds,
        )
        return
    try:
        try:
            if cancellation_token.is_set():
                raise OperationCancelled(call_id, cancellation_token=cancellation_token)

            # Bound the turn so a stuck root agent cannot renew the claim indefinitely.
            async with asyncio.timeout(BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS):
                with detached_root_turn(), job_claim_scope(ownership):
                    status = await run_with_processing_lease(
                        await_with_cancellation(
                            work(ownership), cancellation_token=cancellation_token, call_id=call_id
                        ),
                        ownership,
                        interval_seconds=async_job_payloads.ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS,
                    )
            result = {"status": status} if isinstance(status, str) else status
            await save_results(ownership, _result(True, result))
            await mark_completed(ownership)
        except BackgroundTurnDeferred as exc:
            await _defer(ownership, str(exc), role=role, delay_seconds=defer_seconds)
        except BatchJobClaimLost:
            return
        except OperationCancelled as exc:
            if execution_status_for_terminal_outcome(exc.terminal_outcome) == "cancelled":
                await mark_cancelled(job_id, f"{role} cancelled ({exc.terminal_outcome})")
            elif exc.terminal_outcome == TERMINAL_OUTCOME_INCOMPLETE:
                # Cancellation state was unverifiable; never run, never count it as a failure.
                await _defer(ownership, "Cancellation state is unavailable", role=role, delay_seconds=defer_seconds)
            else:
                await _fail_or_retry(ownership, exc, role=role, max_attempts=max_attempts)
        except Exception as exc:  # noqa: BLE001 - real failures follow the operation's finite attempt policy
            logger.warning("Internal wake job failed", event="batch.wake.job_failed", exc_info=True)
            await _fail_or_retry(ownership, exc, role=role, max_attempts=max_attempts)
    finally:
        await deregister_call(call_id)


async def _fail_or_retry(ownership: BatchJobOwnership, exc: Exception, *, role: str, max_attempts: int) -> None:
    error_type = type(exc).__name__
    if isinstance(exc, OperationCancelled):
        error_message = f"{role} stopped ({exc.terminal_outcome})"
    elif isinstance(exc, TimeoutError):
        error_message = f"{role} timed out"
    else:
        error_message = str(exc) or error_type
    outcome = await retry_processing_job(
        ownership,
        error_message,
        max_attempts=max_attempts,
        retry_backoff_seconds=INTERNAL_WAKE_RETRY_BACKOFF_SECONDS,
    )
    if outcome is RetryProcessingOutcome.CLAIM_LOST:
        return
    logger.warning(
        "Internal wake job failed",
        event="internal_wake_job.failed",
        data={
            "job_id": ownership.job_id,
            "role": role,
            "error_type": error_type,
            "requeued": outcome is RetryProcessingOutcome.REQUEUED,
        },
        exc_info=exc,
    )
    if outcome is RetryProcessingOutcome.REQUEUED:
        return
    await save_results(ownership, _result(False, {"error_type": error_type, "error_message": error_message}))
    await mark_failed(ownership, error_message)


__all__ = ["INTERNAL_WAKE_JOB_MAX_ATTEMPTS", "run_internal_wake_job"]
