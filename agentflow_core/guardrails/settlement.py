"""Settlement of a positive background prompt verdict on its conversation run.

The verdict is one record, ``conversation_runs.metadata.guardrails.evaluations["prompt:background"]``. It is written
``block_pending``; the worker that applies the block claims it (``block_applying``) and renews the claim while the
cancelled answer winds down. The answer replacement records ``blocked`` in its own transaction; every other outcome
is settled ``superseded`` or ``blocked_not_applied`` here. Every transition is a compare-and-set on the record, so the
live worker and stale recovery cannot both settle it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any, Literal

from agentflow_core.cancellation import wait_for_call_inactive
from agentflow_core.database.base import ConversationRunData
from agentflow_core.guardrails import evaluation_store
from agentflow_core.guardrails.constants import GuardrailEvaluationStatus
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.async_tasks import bounded_gather
from agentflow_core.utils.datetime_utils import as_utc_aware, utc_now_aware

logger = get_logger()

PROMPT_BACKGROUND_EVALUATION_KEY = "prompt:background"
STALE_SETTLEMENT_AFTER = timedelta(minutes=15)
"""A claim or pending verdict older than this belongs to a worker that is gone; the live apply loop stops here too."""

_PENDING_STATUSES = frozenset({GuardrailEvaluationStatus.BLOCK_PENDING, GuardrailEvaluationStatus.BLOCK_APPLYING})

UnappliedPromptGuardrailBlockOutcome = Literal[
    GuardrailEvaluationStatus.SUPERSEDED,
    GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED,
]
PromptGuardrailBlockOutcome = Literal[GuardrailEvaluationStatus.BLOCKED] | UnappliedPromptGuardrailBlockOutcome
"""Terminal result of applying a positive prompt-guardrail verdict."""


async def _transition(
    run_id: str,
    *,
    expected: GuardrailEvaluationStatus,
    updates: dict[str, Any],
    expected_record: dict[str, Any] | None = None,
) -> bool:
    updated = await evaluation_store.update_guardrail_evaluation_if_status(
        run_id,
        evaluation_key=PROMPT_BACKGROUND_EVALUATION_KEY,
        expected_status=expected,
        evaluation_updates=updates,
        expected_record=expected_record,
    )
    return updated is not None


async def claim_block_application(run_id: str | None) -> bool:
    """Move ``block_pending`` to ``block_applying``; a run without a record has nothing to fence."""
    if run_id is None:
        return True
    started_at = utc_now_aware().isoformat()
    return await _transition(
        run_id,
        expected=GuardrailEvaluationStatus.BLOCK_PENDING,
        updates={
            "status": GuardrailEvaluationStatus.BLOCK_APPLYING,
            "apply_started_at": started_at,
            "apply_heartbeat_at": started_at,
        },
    )


async def renew_block_application(run_id: str | None) -> bool:
    """Renew this worker's claim; ``False`` means stale recovery settled the record first."""
    if run_id is None:
        return True
    return await _transition(
        run_id,
        expected=GuardrailEvaluationStatus.BLOCK_APPLYING,
        updates={"apply_heartbeat_at": utc_now_aware().isoformat()},
    )


async def finalize_unapplied_block(
    run_id: str | None,
    *,
    outcome: UnappliedPromptGuardrailBlockOutcome,
    error_type: str | None,
    error_message: str | None,
) -> None:
    """Record an outcome that left the answer untouched, from the state this worker holds.

    A worker that never claimed the record (the target was superseded first, or the claim raised) settles it from
    ``block_pending``. ``blocked`` is never recorded here: it commits with the answer replacement.
    """
    if outcome not in (GuardrailEvaluationStatus.SUPERSEDED, GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED):
        raise ValueError("Applied guardrails must commit with their answer replacement")
    if run_id is None:
        return
    updates: dict[str, Any] = {"status": outcome}
    if error_type is not None:
        updates["error_type"] = error_type
    if error_message is not None:
        updates["error_message"] = error_message
    if await _transition(run_id, expected=GuardrailEvaluationStatus.BLOCK_APPLYING, updates=updates):
        return
    await _transition(run_id, expected=GuardrailEvaluationStatus.BLOCK_PENDING, updates=updates)


def _pending_record(run: ConversationRunData) -> Mapping[str, Any] | None:
    guardrails = run.metadata.get("guardrails")
    if not isinstance(guardrails, Mapping):
        return None
    evaluations = guardrails.get("evaluations")
    if not isinstance(evaluations, Mapping):
        return None
    record = evaluations.get(PROMPT_BACKGROUND_EVALUATION_KEY)
    if not isinstance(record, Mapping) or record.get("status") not in _PENDING_STATUSES:
        return None
    return record


def run_has_pending_settlement(run: ConversationRunData) -> bool:
    """Whether a background prompt block on this run is still being applied."""
    return _pending_record(run) is not None


def _settlement_activity_at(record: Mapping[str, Any]) -> datetime:
    """The last time the settling worker touched ``record``: its heartbeat once claimed, else the verdict time."""
    key = "apply_heartbeat_at" if record["status"] == GuardrailEvaluationStatus.BLOCK_APPLYING else "evaluated_at"
    value = record[key]
    if not isinstance(value, str):
        raise ValueError(f"Guardrail settlement {key} must be an ISO timestamp")
    # Records written before CQ-038 carry naive UTC wall-clock strings; newer ones carry the +00:00 offset.
    return as_utc_aware(datetime.fromisoformat(value))


async def _recover_stale_settlement(run: ConversationRunData) -> bool:
    record = _pending_record(run)
    if record is None or utc_now_aware() - _settlement_activity_at(record) <= STALE_SETTLEMENT_AFTER:
        return False
    if run.root_call_id is not None and not await wait_for_call_inactive(
        run.root_call_id, timeout=0.0, poll_interval=0.05
    ):
        return False
    recovered = await _transition(
        run.id,
        expected=GuardrailEvaluationStatus(record["status"]),
        expected_record=dict(record),
        updates={
            "status": GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED,
            "error_type": "GuardrailSettlementInterrupted",
            "error_message": "Guardrail settlement was interrupted after cancellation and could not be resumed.",
            "recovered_at": utc_now_aware().isoformat(),
        },
    )
    if recovered:
        logger.warning(
            f"Recovered stale prompt guardrail settlement for run {run.id}",
            event="prompt_guardrails.block_apply_recovered",
            data={"conversation_id": run.conversation_id, "run_id": run.id},
        )
    return recovered


async def recover_stale_settlements(runs: Iterable[ConversationRunData]) -> bool:
    """Settle ``blocked_not_applied`` every pending block whose worker is gone; ``True`` when any run changed.

    A run whose root call is still active is left alone, and so is a record its worker renewed after ``runs`` was
    read. Failures are logged per run and do not stop the others.
    """
    pending = [run for run in runs if run_has_pending_settlement(run)]
    results = await bounded_gather(*(_recover_stale_settlement(run) for run in pending), return_exceptions=True)
    recovered = False
    for run, result in zip(pending, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            logger.warning(
                f"Failed to recover stale prompt guardrail settlement for run {run.id}",
                event="prompt_guardrails.block_apply_recovery_failed",
                data={
                    "conversation_id": run.conversation_id,
                    "run_id": run.id,
                    "error_type": type(result).__name__,
                },
            )
        else:
            recovered = recovered or result
    return recovered
